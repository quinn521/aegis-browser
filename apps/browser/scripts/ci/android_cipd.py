"""Verify installed Android host tools against the CIPD archives pinned for Chromium."""
import argparse
import ast
from contextlib import ExitStack, contextmanager, nullcontext
import base64
import errno
import hashlib
import json
import os
import re
from pathlib import Path, PurePosixPath
import shutil
import stat
import struct
import sys
import subprocess  # nosec B404 - literal argument arrays, no shell
import tempfile
import time
import zipfile


PINS = Path(__file__).resolve().parents[2] / 'ci-pins' / 'android-cipd-linux-amd64.json'
BUILD_INPUTS = Path(__file__).resolve().parents[2] / 'config' / 'android-cipd-build-inputs.json'
BUNDLETOOLS = 'src/third_party/android_build_tools/bundletool/cipd'
INSTRUMENTATION_TOOLS = {'src/third_party/hamcrest/cipd', 'src/third_party/aosp_dalvik/cipd'}
DAWN = 'src/third_party/dawn'
DAWN_GO_DIRECTORIES = frozenset(f'{DAWN}/tools/golang/linux-{arch}' for arch in ('amd64', 'arm64'))
GCLIENT_ARGS = 'src/build/config/gclient_args.gni'
REQUIRED_GENERATED_FILES = frozenset((
    GCLIENT_ARGS,
    'src/build/util/LASTCHANGE',
    'src/build/util/LASTCHANGE.committime',
    'src/build/util/MINIBRANCH',
    'src/gpu/config/gpu_lists_version.h',
    'src/skia/ext/skia_commit_hash.h',
    'src/gpu/webgpu/DAWN_VERSION',
    'src/gpu/webgpu/dawn_commit_hash.h',
))
GIT_HOOK_NAMES = (
    'applypatch-msg', 'commit-msg', 'fsmonitor-watchman', 'p4-changelist', 'p4-post-changelist',
    'p4-pre-submit', 'p4-prepare-changelist', 'post-applypatch', 'post-checkout', 'post-commit',
    'post-index-change', 'post-merge', 'post-receive', 'post-rewrite', 'post-update', 'pre-applypatch',
    'pre-auto-gc', 'pre-commit', 'pre-merge-commit', 'pre-push', 'pre-rebase', 'pre-receive',
    'prepare-commit-msg', 'proc-receive', 'push-to-checkout', 'reference-transaction',
    'sendemail-validate', 'update',
)


def require_free_space(path, reserve, *, incoming=0):
    if reserve is not None and shutil.disk_usage(path).free < reserve + incoming:
        raise ValueError(f'Private Android storage lacks its free-space reserve: {path}')


def stream_digest(stream, destination=None, *, size=None, before_write=None):
    digest = hashlib.sha256()
    total = 0
    for chunk in iter(lambda: stream.read(1024 * 1024), b''):
        total += len(chunk)
        if size is not None and total > size:
            raise ValueError('Package input grew beyond its verified size')
        digest.update(chunk)
        if destination is not None:
            if before_write is not None:
                before_write(len(chunk))
            if destination.write(chunk) != len(chunk):
                raise OSError('Incomplete write into private CIPD staging')
    if size is not None and total != size:
        raise ValueError('Package input ended before its verified size')
    return digest.digest()


def relative_path(name):
    path = PurePosixPath(name)
    if not path.parts or path.is_absolute() or '..' in path.parts or path.as_posix() != name:
        raise ValueError(f'Invalid package path: {name!r}')
    return path


def package_directory(source, subdir):
    # gclient keeps the solution name even if the source is mounted at a different path.
    relative = relative_path(subdir).relative_to('src')
    directory = source / relative
    if not relative.parts or directory.resolve(strict=True) != directory:
        raise ValueError(f'Invalid CIPD installation directory: {directory}')
    return directory


def directory_snapshot(directory):
    """Retain metadata for both files and directories, including the installation root."""
    entries = {}
    pending = [directory]
    while pending:
        path = pending.pop()
        entry = path.lstat()
        entries[path.relative_to(directory).as_posix()] = (
            entry.st_dev, entry.st_ino, entry.st_mode, entry.st_size, entry.st_ctime_ns, entry.st_mtime_ns)
        if stat.S_ISDIR(entry.st_mode):
            pending.extend(path.iterdir())
    return entries


def mount_path(value):
    # mountinfo escapes spaces, tabs, newlines and backslashes as octal bytes.
    return Path(os.fsdecode(re.sub(rb'\\([0-7]{3})', lambda m: bytes([int(m[1], 8)]), value)))


def linux_mounts():
    with Path('/proc/self/mountinfo').open('rb') as stream:
        for line in stream:
            fields = line.split()
            yield fields[2], mount_path(fields[3]), mount_path(fields[4])


def require_unmounted_source(source, *, mounts=None):
    # A mounted solution alone does not identify the site managing its inode.
    if not sys.platform.startswith('linux'):
        return
    mounts = linux_mounts() if mounts is None else mounts
    if any(target == source for _, _, target in mounts):
        raise ValueError('Set CHROMIUM_ROOT to the registered site for a mounted Android source')


def mount_alias_paths(directory, entry, mounts):
    """Map a directory into the other mount views of its filesystem."""
    device = f'{os.major(entry.st_dev)}:{os.minor(entry.st_dev)}'.encode()
    same_device = [(root, target) for dev, root, target in mounts if dev == device]
    seen = {directory}
    for root, target in same_device:
        if directory.is_relative_to(target):
            physical = root / directory.relative_to(target)
            for other_root, other_target in same_device:
                if physical.is_relative_to(other_root):
                    alias = other_target / physical.relative_to(other_root)
                    if alias not in seen:
                        seen.add(alias)
                        yield alias


def same_visible_entry(path, entry):
    try:
        return os.path.samestat(path.stat(), entry)
    except (FileNotFoundError, NotADirectoryError):
        return False


def require_registered_mount_view(site, *paths, subtrees=False, mounts=None):
    """Check mounts along selected paths, including their contents for a tree."""
    if not sys.platform.startswith('linux'):
        return
    mounts = list(linux_mounts()) if mounts is None else mounts
    selected = [path.relative_to(site) for path in paths]
    site_entry = site.stat()
    for alias in mount_alias_paths(site, site_entry, mounts):
        for _, _, target in mounts:
            if target == alias or not target.is_relative_to(alias):
                continue
            nested = target.relative_to(alias)
            if any(path.is_relative_to(nested) or (subtrees and nested.is_relative_to(path)) for path in selected):
                # Only an alternate view of this actual site can identify a
                # mount hidden from the operation.
                if same_visible_entry(alias, site_entry) and not same_visible_entry(site / nested, target.stat()):
                    raise ValueError(f'Use the registered Android mount view for {site / nested}')


def require_writable_site(site, *, checkout='src', inspect_git=True, desktop_output=False):
    if sys.platform.startswith('linux'):
        site = site.resolve(strict=True)
        mounts = list(linux_mounts())
        source = site / checkout
        require_unmounted_source(source, mounts=mounts)
        # A writer may sync multiple gclient solutions, use an alternate config
        # or rotate the checkout. Its lease covers the whole registered site.
        require_registered_mount_view(site, site, subtrees=True, mounts=mounts)
        v8 = source / 'v8'
        if os.path.lexists(v8):
            require_patch_v8(site, v8, mounts=mounts)
        # Patch writers can write throughout src. Inspect all nested file and
        # directory mounts, and check that the output parent is a physical path.
        require_sync_solutions(site, [checkout, checkout + '/out'], mounts=mounts)
        if inspect_git:
            desktop_only = (desktop_output and site_registration(site, android=False) is None
                            and not android_site_evidence(site))
            for repository in (source, v8):
                require_sync_repository(site, repository, desktop_only=desktop_only)


def require_owned_mount(directory, mounts, message):
    mounted = [(dev, root) for dev, root, target in mounts if target == directory]
    if not mounted:
        return
    entry, parent = directory.stat(), directory.parent.stat()
    for alias in mount_alias_paths(directory, entry, mounts):
        if (same_visible_entry(alias, entry)
                and (alias.name != directory.name or not same_visible_entry(alias.parent, parent))):
            raise ValueError(message)
    # A filesystem root can be a dedicated volume. For a bind of a subtree,
    # verify its original parent through a mount exposing that ancestor. Two
    # views of the same bind alone cannot identify the site that owns it.
    for dev, root in mounted:
        if root == Path('/'):
            continue
        for other_dev, other_root, target in mounts:
            if dev == other_dev and root.parent.is_relative_to(other_root):
                original = target / root.relative_to(other_root)
                if (original.name == directory.name and same_visible_entry(original, entry)
                        and same_visible_entry(original.parent, parent)):
                    break
        else:
            raise ValueError(message)


def require_sync_solutions(site, names, *, files=(), mounts=None):
    if mounts is None:
        mounts = list(linux_mounts()) if sys.platform.startswith('linux') else []
    checked = set()
    roots = set()
    message = 'gclient solution is mounted from outside its registered site'
    # GCS writes named files and sidecars. Check each name relative to its own
    # object directory and validate the parent chain before conversion.
    outputs = {Path(directory) / relative_path(filename) for directory, filename in files}
    for name in [*names, *(str(output.parent) for output in outputs if output.parent != Path('.'))]:
        relative = Path(name) if isinstance(name, str) else None
        if relative is None or relative.is_absolute() or not relative.parts or '..' in relative.parts:
            raise ValueError('Every gclient solution must be inside the registered Chromium site')
        roots.add(site / relative)
        directory = site
        for part in relative.parts:
            directory /= part
            if directory in checked:
                continue
            checked.add(directory)
            if directory.is_symlink() or (directory.exists() and not directory.is_dir()):
                raise ValueError('Every gclient solution must be a physical directory inside the registered Chromium site')
            if directory.is_dir():
                require_owned_mount(directory, mounts, message)
    for output in outputs:
        target = site / output
        try:
            entry = target.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(entry.st_mode) or entry.st_nlink != 1:
            raise ValueError(f'Expected a physical, unshared gclient output file: {target}')
        require_owned_mount(target, mounts, message)
    # New DEPS entries need not exist in the previous _entries file. Check all
    # mountpoints in each writable solution, including file mounts, before sync.
    for _, _, target in mounts:
        if target not in checked and any(root in roots for root in target.parents):
            require_owned_mount(target, mounts, message)
            checked.add(target)


def previous_sync_entries(path):
    try:
        entry = path.lstat()
    except FileNotFoundError:
        return {}
    if not stat.S_ISREG(entry.st_mode):
        raise ValueError('Expected a regular gclient entries file')
    flags = os.O_RDONLY | getattr(os, 'O_NONBLOCK', 0) | getattr(os, 'O_NOFOLLOW', 0)
    with os.fdopen(os.open(path, flags), 'rb') as stream:
        if not os.path.samestat(entry, os.fstat(stream.fileno())):
            raise ValueError('The gclient entries file changed before sync')
        tree = ast.parse(stream.read(), filename=str(path))
    if not tree.body:
        return {}
    if (len(tree.body) != 1 or not isinstance(tree.body[0], ast.Assign)
            or len(tree.body[0].targets) != 1 or not isinstance(tree.body[0].targets[0], ast.Name)
            or tree.body[0].targets[0].id != 'entries'):
        raise ValueError('Expected the dependency entries written by gclient')
    entries = ast.literal_eval(tree.body[0].value)
    if not isinstance(entries, dict) or not all(isinstance(name, str) for name in entries):
        raise ValueError('Expected the dependency entries written by gclient')
    return entries


def require_previous_sync_paths(site, config):
    require_sync_solutions(site, ['.cipd'], files=[('.', name) for name in
                           (config + '_entries', '.gcs_entries', '.gclient_previous_sync_commits',
                            '.gclient_previous_custom_vars')])
    entries = previous_sync_entries(site / (config + '_entries'))
    require_sync_solutions(site, (name.partition(':')[0] for name, url in entries.items() if url))
    require_gcs_manifests(site, gcs_directories(site))


def gcs_directories(site):
    require_sync_solutions(site, [], files=[('.', '.gcs_entries')])
    ledger = site / '.gcs_entries'
    if not ledger.exists():
        return set()
    contents = json.loads(ledger.read_bytes().strip() or b'{}')
    if not isinstance(contents, dict) or any(not isinstance(value, dict) for value in contents.values()):
        raise ValueError('Invalid GCS installation ledger')
    return {str(relative_path(name)) for group in contents.values() for name in group}


def require_sync_repository(site, directory, *, desktop_only=False):
    pointer = directory / '.git'
    if not os.path.lexists(pointer):
        return
    query = source_query(directory, 'git')
    git_dir = Path(query('rev-parse', '--absolute-git-dir')).resolve(strict=True)
    common = Path(query('rev-parse', '--path-format=absolute', '--git-common-dir')).resolve(strict=True)
    # Desktop output operations leave registered Git metadata in place.
    if (desktop_only and not pointer.is_symlink() and pointer.is_file()
            and git_dir.parent == common / 'worktrees'):
        return
    if (pointer.is_symlink() or common != git_dir or not git_dir.is_relative_to(site)
            or (pointer.is_file() and not query('config', '--default', '', '--get', 'core.worktree'))):
        raise ValueError(f'Git metadata does not belong to the registered checkout: {directory}')
    require_sync_solutions(site, [str(git_dir.relative_to(site))])
    require_private_git_metadata(git_dir)
    if not desktop_only:
        require_inert_git_metadata(directory, query)


def require_private_git_metadata(git_dir):
    pending = [git_dir]
    while pending:
        folder = pending.pop()
        with os.scandir(folder) as entries:
            for entry in entries:
                if folder == git_dir and entry.name in ('objects', 'modules', 'hooks'):
                    continue
                if entry.is_dir(follow_symlinks=False):
                    pending.append(Path(entry.path))
                elif (not entry.is_file(follow_symlinks=False)
                      or os.lstat(entry.path).st_nlink != 1):
                    raise ValueError(f'Shared Git metadata would move or change another checkout: {entry.path}')


def require_gcs_manifests(site, directories):
    directories = set(directories)
    if not directories:
        return
    require_sync_solutions(site, directories)
    for directory in directories:
        parent = site / directory
        for manifest in parent.glob('.*_content_names'):
            require_sync_solutions(site, [], files=[(directory, manifest.name)])
            members = json.loads(manifest.read_bytes())
            if not isinstance(members, list):
                raise ValueError(f'Expected a list of GCS archive members: {manifest}')
            parents = set()
            for member in members:
                path = Path(member)
                if path.is_absolute() or '..' in path.parts or path.drive:
                    raise ValueError(f'GCS cleanup path leaves its registered directory: {member}')
                if path.parts:
                    parents.add(str((parent / path.parent).relative_to(site)))
            require_sync_solutions(site, parents)


def posix_acl(path, name):
    try:
        return os.getxattr(path, name, follow_symlinks=False)
    except OSError as error:
        if error.errno in (errno.ENODATA, errno.ENOTSUP):
            return None
        raise


def require_matching_access(active, prepared, left, right, *, mode_mask=0o7777):
    if os.name != 'posix' or os.path.samestat(left, right):
        return
    def access(entry):
        return entry.st_uid, entry.st_gid, entry.st_mode & mode_mask
    if access(left) != access(right):
        raise ValueError(f'Prepared dependency permissions differ: {prepared}')
    if sys.platform.startswith('linux') and not stat.S_ISLNK(left.st_mode):
        names = ['system.posix_acl_access']
        if stat.S_ISDIR(left.st_mode):
            names.append('system.posix_acl_default')
        for name in names:
            if posix_acl(active, name) != posix_acl(prepared, name):
                raise ValueError(f'Prepared dependency ACL differs: {prepared}')


def require_matching_payload(active, prepared, *, permissions=False):
    """Compare the two registered deployments without following directory links."""
    todo = [(active, prepared)]
    while todo:
        current, incoming = todo.pop()
        left, right = current.lstat(), incoming.lstat()
        if stat.S_IFMT(left.st_mode) != stat.S_IFMT(right.st_mode):
            raise ValueError(f'Prepared dependency type differs: {incoming}')
        if permissions:
            require_matching_access(current, incoming, left, right)
        if stat.S_ISDIR(left.st_mode):
            names = set(os.listdir(current))
            if names != set(os.listdir(incoming)):
                raise ValueError(f'Prepared dependency contents differ: {incoming}')
            todo.extend((current / name, incoming / name) for name in names)
        elif stat.S_ISLNK(left.st_mode):
            if os.readlink(current) != os.readlink(incoming):
                raise ValueError(f'Prepared dependency link differs: {incoming}')
        elif stat.S_ISREG(left.st_mode):
            error = f'Prepared dependency file differs: {incoming}'
            if left.st_size != right.st_size or (left.st_mode ^ right.st_mode) & 0o111:
                raise ValueError(error)
            if not os.path.samestat(left, right):
                with (installed_regular_file(current, left, error) as first,
                      installed_regular_file(incoming, right, error) as second):
                    if stream_digest(first, size=left.st_size) != stream_digest(second, size=right.st_size):
                        raise ValueError(error)
        else:
            raise ValueError(f'Unsupported registered dependency entry: {current}')


def require_git_access(site, current, incoming, queries, stores):
    if os.name != 'posix':
        return
    left, right = (Path(query('rev-parse', '--absolute-git-dir')) for query in queries)
    if (incoming / '.git').is_file():
        previous = current / '.git' if (current / '.git').is_file() else left / 'HEAD'
        require_matching_access(previous, incoming / '.git', previous.stat(),
                                (incoming / '.git').stat(), mode_mask=0o444)
    # Repacking changes object names and write bits. New objects must be
    # readable by the same accounts as HEAD; new directories must be traversable.
    # A newly introduced alternate or object symlink also introduces a
    # traversal requirement outside the checkout. Common ancestors and
    # stores already used by the active checkout retain their permissions.
    checked = {left, *left.parents}
    def check_ancestors(target):
        for parent in target.parents:
            if parent in checked:
                break
            checked.add(parent)
            details = parent.stat()
            acl = sys.platform.startswith('linux') and posix_acl(parent, 'system.posix_acl_access')
            if details.st_mode & 0o111 == 0o111 and not acl:
                continue
            for reference in (site, left):
                try:
                    require_matching_access(reference, parent, reference.stat(), details, mode_mask=0o111)
                    break
                except ValueError:
                    if reference == left:
                        raise

    check_ancestors(right)
    pending = [(right, left, True)]
    for alternate in stores[1] - stores[0] - {right / 'objects'}:
        check_ancestors(alternate)
        pending.append((alternate, left / 'objects', False))
    visited = set()
    while pending:
        path, previous, mutable = pending.pop()
        if path.is_symlink():
            path = path.resolve(strict=True)
            check_ancestors(path)
        metadata = path.stat()
        directory = stat.S_ISDIR(metadata.st_mode)
        reference = previous
        if not previous.exists() or previous.is_dir() != directory:
            reference = left if directory else left / 'HEAD'
        mask = (0o7777 if mutable else 0o555) if directory else 0o444
        if path.is_relative_to(right / 'logs') and not directory:
            mask = 0o666  # Git appends reflogs in place.
        require_matching_access(reference, path, reference.stat(), metadata, mode_mask=mask)
        if directory and (path, mutable) not in visited:
            visited.add((path, mutable))
            pending.extend((child, previous / child.name, mutable) for child in path.iterdir()
                           if path != right or child.name not in ('hooks', 'modules'))


def require_rotation_counter(site):
    counter = Path('out/AegisAndroid/.aegis-ci/build-number.json')
    def consumed(checkout):
        require_sync_solutions(site, [], files=[(checkout, counter.as_posix())])
        path = site / checkout / counter
        if not path.exists():
            return 0
        number = json.loads(path.read_bytes())['number']
        if type(number) is not int or number < 0:
            raise ValueError(f'Invalid Android build number: {path}')
        return number
    if consumed('src.next') < consumed('src'):
        raise ValueError('Prepared checkout would lower the consumed Android build number')


def require_rotation_registrations(site):
    # Registration belongs to the site, while the exchange moves only the two
    # checkouts. Verify the incoming copy against every retained entries file
    # and include packages independently installed at this site's CIPD root.
    exchanged_names = {'src': 'src.next', 'src.next': 'src'}
    require_rotation_counter(site)

    def counterpart(relative):
        return PurePosixPath(exchanged_names[relative.parts[0]], *relative.parts[1:])

    git_dirs, payloads = set(), set()
    revisions = {}
    for name in gcs_directories(site):
        relative = relative_path(name)
        if relative.parts[0] in exchanged_names and (
                os.path.lexists(site / relative) or os.path.lexists(site / counterpart(relative))):
            payloads.add(relative)
    for path in site.glob('*_entries'):
        if path.name == '.gcs_entries':
            continue
        if not path.is_file() and not path.is_symlink():
            continue
        # Recognize depot_tools' entries name for canonical and alternate configs.
        if not os.path.lexists(site / path.name.removesuffix('_entries')) and not path.name.startswith('.gclient'):
            continue
        for key, url in previous_sync_entries(path).items():
            if not url:
                continue
            name, kind, _ = key.partition(':')
            relative = relative_path(name)
            if relative.parts[0] in exchanged_names:
                (payloads if kind else git_dirs).add(relative)
                if not kind and isinstance(url, str):
                    pin = re.search(r'@([a-fA-F0-9]{40}|[a-fA-F0-9]{64})$', url)
                    if pin:
                        revisions.setdefault(relative, set()).add(pin[1].lower())
    if os.path.lexists(site / '.cipd'):
        client = os.environ.get('CUSTOM_CIPD_CLIENT') or shutil.which('cipd')
        if not client:
            raise ValueError('Set CUSTOM_CIPD_CLIENT to inspect the site before rotation')
        with tempfile.TemporaryDirectory(prefix='aegis-rotation-cipd-') as temp:
            inventory = Path(temp) / 'installed.json'
            run_tool([client, 'installed', '-root', str(site), '-json-output', str(inventory)])
            installed = json.loads(inventory.read_bytes())['result'] or {}
        for subdir, packages in installed.items():
            if not packages:
                continue
            if subdir in ('', '.'):
                payloads.add(PurePosixPath('src'))
                continue
            relative = relative_path(subdir)
            if relative.parts[0] in exchanged_names:
                payloads.add(relative)
    # Unsynced and legacy sites may have no copy of some hook outputs.
    # Preserve every output present under either checkout name.
    for name in sorted(REQUIRED_GENERATED_FILES):
        generated = PurePosixPath(name)
        incoming = counterpart(generated)
        if os.path.lexists(site / generated) or os.path.lexists(site / incoming):
            require_sync_solutions(site, [], files=[('.', str(generated)), ('.', str(incoming))])
            require_matching_payload(site / generated, site / incoming, permissions=True)
    paths = git_dirs | payloads
    require_sync_solutions(site, [str(path) for path in paths] +
                           [str(counterpart(path)) for path in paths])
    moving = (site / 'src', site / 'src.next')
    def fail_walk(error):
        raise error

    # Reverse registrations also require checking the tree becoming active.
    git_dirs |= {counterpart(entry) for entry in git_dirs if entry.parts[0] == 'src.next'}
    registered = git_dirs | {counterpart(entry) for entry in git_dirs}
    for root in moving:
        for folder, directories, filenames in os.walk(root, onerror=fail_walk):
            if '.git' in directories:
                directories.remove('.git')
            elif '.git' not in filenames:
                continue
            nested = Path(folder)
            if nested != root and PurePosixPath(nested.relative_to(site)) not in registered:
                if (nested / '.git').is_symlink():
                    raise ValueError(f'Redirected nested Git directory: {nested}')
                relative = PurePosixPath(nested.relative_to(site))
                # Rotation preserves dependencies. Introducing a repository
                # with no active revision to compare requires a locked sync.
                git_dirs.add(relative if root == moving[0] else counterpart(relative))
                registered.update((relative, counterpart(relative)))
                require_sync_solutions(site, [str(relative), str(counterpart(relative))])
    # Both top-level object databases must survive the exchange, including
    # fresh checkouts which have no gclient entries yet.
    for relative in sorted(git_dirs | {PurePosixPath('src')}):
        current = site / relative
        incoming = site / counterpart(relative)
        queries = []
        stores = []
        for directory in (current, incoming):
            git_dir = directory / '.git'
            if git_dir.is_symlink() or not git_dir.exists():
                raise ValueError(f'Prepared checkout lacks the registered Git dependency: {directory}')
            query = source_query(directory, 'git')
            stores.append(require_relocatable_git(directory, query, moving))
            queries.append(query)
        require_sync_repository(site, incoming)
        require_git_access(site, current, incoming, queries, stores)
        if relative not in git_dirs:
            require_rotation_base(current, queries, v8=False)
            revision = queries[1]('rev-parse', '--verify', 'HEAD^{commit}')
            require_tracked_checkout(current, incoming, queries[1], revision, allow_new=True)
            continue
        commits = [query('rev-parse', '--verify', 'HEAD^{commit}') for query in queries]
        if commits[0] != commits[1]:
            raise ValueError(f'Prepared Git dependency differs from the active registration: {incoming}')
        if relative.parts[1:] in ((), ('v8',)):
            for pin in revisions.get(relative, ()):
                queries[1]('merge-base', '--is-ancestor', pin, 'HEAD')
            require_rotation_base(site / relative.parts[0], queries, v8=len(relative.parts) > 1)
        elif revisions.get(relative, set()) - {commits[1]}:
            raise ValueError(f'Prepared Git dependency differs from its registered revision: {incoming}')
        require_tracked_checkout(current, incoming, queries[1], commits[0])
    declarations = git_dirs | ({PurePosixPath('src')} if payloads or git_dirs else set())
    for relative in sorted(declarations):
        current, incoming = site / relative, site / counterpart(relative)
        for filename in ('DEPS', '.gitmodules'):
            if os.path.lexists(current / filename) or os.path.lexists(incoming / filename):
                require_matching_payload(current / filename, incoming / filename)
    # A separate build account must also be able to traverse the directories
    # above its installed packages. Check shared ancestors only once.
    ancestors = {parent for relative in payloads for parent in relative.parents if parent.parts}
    for relative in sorted(ancestors - payloads):
        current, incoming = site / relative, site / counterpart(relative)
        require_matching_access(current, incoming, current.lstat(), incoming.lstat())
    for relative in sorted(payloads):
        if not any(ancestor in payloads for ancestor in relative.parents):
            require_matching_payload(site / relative, site / counterpart(relative), permissions=True)


def require_rotation_base(source, queries, *, v8):
    pin = Path(__file__).resolve().parents[2] / 'ci-pins/android.json'
    active, prepared = queries
    # Use the same committed pin as fetch-chromium, including when the
    # worktree copy has been edited or removed. Exported scripts may ship
    # the pin without a product Git repository.
    product = next((root for root in (pin.parents[1], pin.parents[3])
                    if (root / '.git').exists()), None)
    if product is not None or pin.is_file():
        contents = (source_query(product, 'git')('show', 'HEAD:' + pin.relative_to(product).as_posix())
                    if product is not None else pin.read_bytes())
        base = json.loads(contents)['commit']
        if not re.fullmatch('[0-9a-f]{40}', base):
            raise ValueError('Invalid Android Chromium pin for rotation')
        chromium = source_query(source, 'git') if v8 else active
        if chromium('rev-parse', '--disambiguate=' + base):
            if v8:
                base = chromium('rev-parse', '--verify', base + ':v8')
            prepared('merge-base', '--is-ancestor', base, 'HEAD')
            prepared('rev-list', '--objects', '--no-walk', '--missing=error', '--quiet', base)
            return
    if prepared('rev-parse', '--is-shallow-repository') == 'true':
        shallow = Path(prepared('rev-parse', '--path-format=absolute', '--git-path', 'shallow'))
        previous = Path(active('rev-parse', '--path-format=absolute', '--git-path', 'shallow'))
        retained = set(previous.read_bytes().splitlines()) if previous.is_file() else set()
        if set(shallow.read_bytes().splitlines()) - retained:
            raise ValueError('Prepared checkout loses Git history required for offline replay')


def require_inert_git_metadata(directory, query):
    # The read-only query injects its own hooksPath. Only checkout config can
    # establish that the default hooks will be disabled for a later writer.
    config = query('config', '--no-includes', '--show-scope', '--null', '--list', raw=True)
    fields = config.removesuffix(b'\0').split(b'\0') if config else []
    config_error = f'Executable Git configuration is not allowed at the registered site: {directory}'
    hooks_disabled = False
    for scope, item in zip(fields[::2], fields[1::2], strict=True):
        if scope not in (b'local', b'worktree'):
            continue
        name, _, value = item.partition(b'\n')
        name = name.decode('utf-8').lower()
        executable = (name.startswith(('filter.', 'hook.', 'include.', 'includeif.')) or
                      name in ('core.sshcommand', 'core.editor', 'core.pager', 'sequence.editor',
                               'credential.helper', 'gpg.program', 'gpg.ssh.program') or
                      (name.startswith(('diff.', 'merge.', 'remote.')) and
                       name.rsplit('.', 1)[-1] in ('command', 'textconv', 'driver', 'uploadpack', 'receivepack')) or
                      (name == 'core.fsmonitor' and value.lower() not in (b'false', b'no', b'0')) or
                      (name == 'core.hookspath' and value != os.fsencode(os.devnull)) or
                      (name == 'commit.gpgsign' and value.lower() not in (b'false', b'no', b'0')))
        if executable:
            raise ValueError(f'{config_error}: {name}')
        if name == 'core.hookspath':
            hooks_disabled = True

    common_dir = Path(query('rev-parse', '--path-format=absolute', '--git-common-dir'))
    hooks = common_dir / 'hooks'
    hook_error = f'Executable Git hooks are not allowed at the registered site: {directory}'
    if hooks.is_symlink():
        raise ValueError(hook_error)
    if hooks_disabled:
        if 'GIT_CONFIG_COUNT' in os.environ or 'GIT_CONFIG_PARAMETERS' in os.environ:
            # The writer can inherit command config that takes precedence over
            # a checkout's explicit devnull. Parse it outside the checkout.
            env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
            overrides = [value for scope, value in protected_git_config(directory, 'git', env, 'core.hooksPath')
                         if scope == 'command']
            if overrides and overrides[-1] != os.devnull:
                raise ValueError(f'{config_error}: core.hookspath')
        return
    if hooks.is_dir():
        # Look up Git's filenames directly, including on case-insensitive filesystems.
        for name in GIT_HOOK_NAMES:
            try:
                mode = (hooks / name).lstat().st_mode
            except FileNotFoundError:
                continue
            if stat.S_ISLNK(mode) or (stat.S_ISREG(mode) and mode & 0o111):
                raise ValueError(hook_error)


def require_relocatable_git(directory, query, moving):
    require_inert_git_metadata(directory, query)
    def exchanged(path):
        for root, other in (moving, moving[::-1]):
            if path.is_relative_to(root):
                return other / path.relative_to(root)
        return path

    def portable_reference(base, value):
        if os.name == 'nt':
            spelling = value.as_posix()
            if spelling.startswith('//?/UNC/'):
                value = Path('//' + spelling[8:])
            elif spelling.startswith('//?/') and spelling[5:7] == ':/':
                value = Path(spelling[4:])
        target = (base / value).resolve(strict=True)
        if value.is_absolute():
            return value == target and exchanged(target) == target
        # Require a direct relative pointer from both locations. A textual
        # detour through the old checkout name may resolve correctly only now.
        return (value == Path(os.path.relpath(target, base)) and
                value == Path(os.path.relpath(exchanged(target), exchanged(base))))

    git_dir = Path(query('rev-parse', '--absolute-git-dir'))
    configured = query('config', '--null', '--path', '--default', '', '--get', 'core.worktree', raw=True)
    if configured != b'\0':
        worktree = Path(os.fsdecode(configured.removesuffix(b'\0')))
        # Git resolves core.worktree from its Git directory. An ordinary
        # relative submodule path moves together with its parent checkout.
        if not portable_reference(git_dir, worktree):
            raise ValueError(f'Configured Git worktree would not follow the checkout during rotation: {directory}')
    # An external linked worktree can point back into the moving main clone,
    # even when the main clone's own .git directory is self-contained.
    worktrees = query('worktree', 'list', '--porcelain', '-z', raw=True).split(b'\0')
    if sum(field.startswith(b'worktree ') for field in worktrees) > 1:
        raise ValueError(f'Registered linked Git worktrees depend on the moving checkout: {directory}')
    # Submodule gitfiles may point relatively into their own enclosing clone.
    for pointer in (directory / '.git', git_dir / 'commondir'):
        if pointer.is_file():
            value = Path(os.fsdecode(pointer.read_bytes().removeprefix(b'gitdir: ').rstrip(b'\r\n')))
            if pointer.is_symlink() or not portable_reference(pointer.parent, value):
                raise ValueError(f'Git directory reference would move during rotation: {pointer}')
    # Git enumerates the entire alternate chain, including transitive and
    # relative entries. External reference caches can stay mounted in place.
    common = Path(query('rev-parse', '--path-format=absolute', '--git-common-dir'))
    for storage in {git_dir, common}:
        require_private_git_metadata(storage)
    stores = {common / 'objects'}
    for line in query('-c', 'core.quotePath=true', 'count-objects', '-v').splitlines():
        if line.startswith('alternate: '):
            value = line.removeprefix('alternate: ')
            if value.startswith('"'):
                value = os.fsdecode(ast.literal_eval('b' + value))
            target = Path(value).resolve(strict=True)
            if exchanged(target) != target:
                raise ValueError(f'Git alternate would move during rotation: {value}')
            stores.add(target)
    for store in stores:
        alternates = store / 'info/alternates'
        if not alternates.is_file():
            continue
        for raw in alternates.read_bytes().split(b'\n'):
            if not raw or raw.startswith(b'#'):
                continue
            if raw.startswith(b'"'):
                raw = ast.literal_eval('b' + raw.decode('ascii'))
            value = Path(os.fsdecode(raw))
            if not portable_reference(store.resolve(strict=True), value):
                raise ValueError(f'Git alternate would move during rotation: {value}')
    # count-objects lists alternates only. The primary object directory, or a
    # directory inside it, can be a link into the other checkout that moves.
    pending = [*stores, common / 'refs', common / 'packed-refs', common / 'reftable', git_dir / 'HEAD']
    visited = set()
    while pending:
        path = pending.pop()
        if path.is_symlink():
            if not portable_reference(path.parent, Path(os.readlink(path))):
                raise ValueError(f'Git object directory would move during rotation: {path}')
            path = path.resolve(strict=True)
        if path in visited or not path.is_dir():
            continue
        visited.add(path)
        with os.scandir(path) as entries:
            pending.extend(Path(entry.path) for entry in entries
                           if entry.is_symlink() or entry.is_dir(follow_symlinks=False))
    return stores


@contextmanager
def committed_git_query(source_query, revision):
    """Read the committed index and objects without the checkout's attributes or config."""
    environment = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
    environment.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull, GIT_ATTR_NOSYSTEM='1',
                       GIT_NO_LAZY_FETCH='1', GIT_ALLOW_PROTOCOL='', GIT_TERMINAL_PROMPT='0')
    with ExitStack() as stack:
        command = None

        def query(*arguments):
            nonlocal command
            if command is None:
                objects = source_query('rev-parse', '--path-format=absolute', '--git-path', 'objects')
                directory = stack.enter_context(tempfile.TemporaryDirectory(prefix='aegis-rotation-git-'))
                command = ['git', '--no-replace-objects', '-c', f'core.attributesFile={os.devnull}',
                           '-c', f'core.hooksPath={os.devnull}', '-c', 'core.fsmonitor=false',
                           '-C', directory]
                algorithm = 'sha1' if len(revision) == 40 else 'sha256'
                run_tool([*command, 'init', '-q', '--template=', f'--object-format={algorithm}'], env=environment)
                # Rebuild the index locally and read objects in place, preserving
                # the source's relative object alternates.
                environment['GIT_OBJECT_DIRECTORY'] = objects
                run_tool([*command, 'read-tree', revision], env=environment)
            return run_tool([*command, *arguments], env=environment, raw=True)

        yield query


def committed_crlf_bytes(query, path, blob):
    """Return CRLF checkout bytes or None from a query isolated to committed attributes."""
    attributes = query('check-attr', '--cached', '-z', 'eol', 'text', 'crlf', '--', str(path))
    eol, text, legacy = attributes.split(b'\0')[2::3]
    if eol != b'crlf':
        return None
    if text not in (b'set', b'unset', b'auto', b'input'):
        text = legacy
    if text == b'unset':
        return None
    if text == b'auto':
        # Automatic conversion only expands LF-only text blobs.
        info = query('--literal-pathspecs', 'ls-files', '--eol', '-z', '--', str(path))
        if not info.startswith(b'i/lf '):
            return None
    committed = query('cat-file', 'blob', blob.decode('ascii'))
    # Git leaves existing CRLF intact, including in older mixed-EOL blobs.
    return re.sub(rb'(?<!\r)\n', b'\r\n', committed)


def require_tracked_checkout(active, directory, query, revision, *, allow_new=False):
    if query('diff-index', '--cached', '--name-only', '-z', '--no-ext-diff',
             '--ignore-submodules=none', revision, '--', raw=True):
        raise ValueError(f'Prepared Git index differs from the registered commit: {directory}')
    # Match verify_repository_indexes(). Skip-worktree and assume-unchanged
    # entries pass the byte check below but fail the next Android build.
    for entry in query('-c', 'core.quotePath=true', 'ls-files', '-v').splitlines():
        if not entry.startswith('H '):
            raise ValueError(f'Prepared Git index hides tracked files: {directory}: {entry}')
    entries = query('ls-tree', '-rz', '--full-tree', revision, raw=True)
    with committed_git_query(query, revision) as committed_query:
        require_tracked_files(active, directory, entries, committed_query, revision, allow_new=allow_new)
    if query('ls-files', '--others', '--exclude-standard', '--directory', '--no-empty-directory', '-z', raw=True):
        raise ValueError(f'Prepared Git checkout contains untracked files: {directory}')


def require_tracked_files(active, directory, entries, committed_query, revision, *, allow_new):
    def check_access(path, entry):
        previous = active / path.relative_to(directory)
        if allow_new and not os.path.lexists(previous):
            if stat.S_ISLNK(entry.st_mode):
                return
            folder = stat.S_ISDIR(entry.st_mode)
            reference = active if folder else active / '.git/HEAD'
            require_matching_access(reference, path, reference.stat(), entry,
                                    mode_mask=0o555 if folder else 0o444)
        else:
            require_matching_access(previous, path, previous.lstat(), entry)

    # Read the committed tree and hash the actual bytes. Index stat caches,
    # clean filters and assume-unchanged flags cannot vouch for a build input.
    parents = {directory}
    require_matching_access(active, directory, active.lstat(), directory.lstat())
    algorithm = 'sha1' if len(revision) == 40 else 'sha256'
    for entry in entries.split(b'\0'):
        if not entry:
            continue
        header, name = entry.split(b'\t', 1)
        mode, kind, expected = header.split()
        if kind == b'commit':
            continue  # Each registered Git checkout is checked at its own revision.
        path = directory / os.fsdecode(name)
        ancestor = path.parent
        while ancestor not in parents:
            if not stat.S_ISDIR(ancestor.lstat().st_mode):
                raise ValueError(f'Prepared Git directory differs: {ancestor}')
            check_access(ancestor, ancestor.lstat())
            parents.add(ancestor)
            ancestor = ancestor.parent
        metadata = path.lstat()
        check_access(path, metadata)
        error = f'Prepared Git file differs from the registered commit: {path}'
        digest = hashlib.new(algorithm, usedforsecurity=False)
        if mode == b'120000' and stat.S_ISLNK(metadata.st_mode):
            target = os.fsencode(os.readlink(path))
            digest.update(b'blob %d\0' % len(target))
            digest.update(target)
        elif (mode in (b'100644', b'100755') and stat.S_ISREG(metadata.st_mode)
              and (os.name == 'nt' or (mode == b'100755') == bool(metadata.st_mode & stat.S_IXUSR))):
            digest.update(b'blob %d\0' % metadata.st_size)
            with installed_regular_file(path, metadata, error) as stream:
                for block in iter(lambda: stream.read(1024 * 1024), b''):
                    digest.update(block)
        else:
            raise ValueError(error)
        if digest.hexdigest().encode() != expected:
            if kind == b'blob' and stat.S_ISREG(metadata.st_mode):
                expanded = committed_crlf_bytes(committed_query, os.fsdecode(name), expected)
                if expanded is not None:
                    with installed_regular_file(path, metadata, error) as stream:
                        if stream.read() == expanded:
                            continue
            raise ValueError(error)


def require_patch_v8(site, v8, *, mounts=None):
    if v8.is_symlink() or not v8.is_dir():
        raise ValueError('V8 checkout must be a physical directory owned by the patch site')
    if not sys.platform.startswith('linux'):
        return
    mounts = list(linux_mounts()) if mounts is None else mounts
    require_registered_mount_view(site, v8, mounts=mounts)
    require_owned_mount(v8, mounts, 'V8 checkout is mounted from outside its registered patch site')


def require_external_snapshot(parent, site, source):
    message = 'Use a private job directory outside the Chromium installation for tool snapshots'
    if parent.is_relative_to(site) or parent.is_relative_to(source):
        raise ValueError(message)
    if sys.platform.startswith('linux'):
        entry = parent.stat()
        for alias in mount_alias_paths(parent, entry, list(linux_mounts())):
            if (alias.is_relative_to(site) or alias.is_relative_to(source)) and same_visible_entry(alias, entry):
                raise ValueError(message)


def require_external_distribution(destination, *protected):
    mounts = list(linux_mounts()) if sys.platform.startswith('linux') else []

    def views(path):
        yield path
        if not mounts:
            return
        entry = path.stat()
        for alias in mount_alias_paths(path, entry, mounts):
            if same_visible_entry(alias, entry):
                yield alias

    protected_paths = {view for path in protected for view in views(path)}
    parent_views = set(views(destination.parent))
    destinations = {parent / destination.name for parent in parent_views}
    if destination.exists():
        destinations.update(views(destination))
    for source in protected_paths:
        if (any(parent.is_relative_to(source) for parent in parent_views)
                or any(path.is_relative_to(source) or source.is_relative_to(path) for path in destinations)):
            raise ValueError(f'DIST_DIR must not overlap Chromium source or Android build output: {destination}')


RESERVATION_PREFIX = '.aegis-delivery-reservation-'
COORDINATION_PREFIX = '.aegis-producer-site-'
SITE_REGISTRATION = '.aegis-android-site.json'


def android_site_evidence(site):
    return (os.path.lexists(site / '.aegis-android-sync-architecture')
            or any(entry.name.startswith((COORDINATION_PREFIX, RESERVATION_PREFIX,
                                          '.aegis-private-build-')) for entry in site.iterdir())
            or any(legacy_delivery_run(site / checkout / 'out') is not None
                   for checkout in ('src', 'src.next')))


def site_registration(site, *, android=True):
    """Read administrator-owned registration, never source-supplied metadata.

    Inodes survive a remount of the same filesystem; device numbers need not.
    The protected ancestry and sticky semantics protect the registration and
    both persistent names, including through a whole-site bind alias.
    Generic callers allow unregistered split ownership at desktop-only sites.
    """
    site = Path(site).resolve(strict=True)
    path = site / SITE_REGISTRATION
    source = site / 'src'
    source_uid = source.lstat().st_uid if source.exists() else site.stat().st_uid
    if not os.path.lexists(path):
        # An administrator-owned desktop site can have a developer-owned src.
        # The generic flock itself is not evidence of Android provisioning.
        if site.stat().st_uid != source_uid and (android or android_site_evidence(site)):
            raise ValueError('Have the CI administrator restore the protected Android site registration')
        return None
    root = site.stat()
    # UID 0 is the explicit administrator trust anchor for an upgraded site.
    # Merely being a different UID from the donor does not confer that trust.
    # Provisioning belongs to the trusted administrator's packaging window.
    if root.st_uid != 0:
        raise ValueError('Protected Android site root requires trusted-administrator UID 0 ownership')
    for directory in (*reversed(site.parents), site):
        entry = directory.stat()
        if (entry.st_uid != 0 or entry.st_uid == source_uid
                or (entry.st_mode & 0o022 and not entry.st_mode & stat.S_ISVTX)):
            raise ValueError('Android site root requires protected trusted-administrator ownership distinct from sync UID')
    metadata = path.lstat()
    if (not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != root.st_uid
            or metadata.st_mode & 0o022 or metadata.st_nlink != 1):
        raise ValueError('Android site registration must be protected and administrator-owned')
    registration = json.loads(path.read_bytes())
    if (not isinstance(registration, dict) or type(registration.get('schemaVersion')) is not int
            or registration['schemaVersion'] != 1
            or not isinstance(registration.get('siteId'), str)
            or not re.fullmatch('[0-9a-f]{32}', registration['siteId'])
            or any(type(registration.get(key)) is not int or registration[key] < 0
                   for key in ('syncUid', 'buildUid', 'coordinationInode', 'lockInode'))
            or registration['syncUid'] != source_uid
            or registration['buildUid'] in (0, source_uid)):
        raise ValueError('Invalid protected Android site registration or account identities')
    for name, inode, owner, kind in (
            (COORDINATION_PREFIX + registration['siteId'], registration['coordinationInode'],
             registration['buildUid'], stat.S_ISDIR),
            ('.aegis-cipd.lock', registration['lockInode'], None, stat.S_ISREG)):
        try:
            entry = (site / name).lstat()
        except FileNotFoundError as error:
            raise ValueError('Registered Android coordination or persistent lock is missing; ask the CI administrator to restore it') from error
        if (not kind(entry.st_mode) or entry.st_ino != inode or entry.st_uid == source_uid
                or (owner is not None and (entry.st_uid != owner or entry.st_mode & 0o022))
                or (owner is None and (entry.st_uid not in (root.st_uid, registration['buildUid']) or entry.st_nlink != 1))):
            raise ValueError('Registered Android coordination or persistent lock was replaced or is writable by sync')
    return registration


def require_registered_build_uid(site):
    registration = site_registration(site)
    if registration is not None and os.geteuid() != registration['buildUid']:
        raise ValueError('Android delivery requires the administrator-registered build UID')


def site_coordination(site, *, required=False, protected=False, android=True):
    site = site.resolve(strict=True)
    registration = site_registration(site, android=android or required or protected)
    if protected and registration is None:
        raise ValueError('FORMAL private builds require protected split-account Android site coordination; ask the CI administrator to provision it')
    candidates = list(site.glob(COORDINATION_PREFIX + '*'))
    if not candidates and not required:
        return site  # Legacy single-account sites retain their existing state.
    if len(candidates) != 1:
        raise ValueError('Have the CI administrator provision one Android site coordination directory')
    directory = candidates[0]
    if registration is not None and directory.name != COORDINATION_PREFIX + registration['siteId']:
        raise ValueError('Use the administrator-registered Android site coordination')
    if (not re.fullmatch(re.escape(COORDINATION_PREFIX) + '[0-9a-f]{32}', directory.name)
            or directory.is_symlink() or not directory.is_dir() or directory.resolve() != directory):
        raise ValueError(f'Invalid Android site coordination directory: {directory}')
    require_registered_mount_view(site, directory, subtrees=True)
    if sys.platform.startswith('linux'):
        require_owned_mount(directory, list(linux_mounts()), 'Use the registered site coordination mount')
    return directory


def site_coordination_id(site):
    return site_coordination(site, required=True).name.removeprefix(COORDINATION_PREFIX)


def android_site_identity(configured_site):
    """Capture the site and active checkout from a trusted caller's configuration."""
    site = Path(configured_site)
    if site != site.resolve(strict=True):
        raise ValueError('Configured Android site must be a physical path')
    trusted_build_directory(site)
    site_registration(site)
    source = registered_source_identity(site / 'src', site)
    return _android_checkout_inodes(site.lstat(), source)


def _android_checkout_inodes(site_entry, source_entry):
    return (site_entry.st_dev, site_entry.st_ino), (source_entry.st_dev, source_entry.st_ino)


def read_android_site_config(path, *, candidate=False, include_config=False):
    """Read a protected runner JSON sourceRoot or a local .chromium-root marker."""
    path = Path(path).absolute()
    if trusted_build_directory(path.parent) != path.parent:
        raise ValueError(f'Android site configuration requires a physical parent: {path}')
    entry = path.lstat()
    message = 'Android site configuration must be a protected root- or builder-owned file'
    if (not stat.S_ISREG(entry.st_mode) or entry.st_nlink != 1
            or (os.name == 'posix' and (entry.st_uid not in (0, os.geteuid()) or entry.st_mode & 0o022))):
        raise ValueError(f'{message}: {path}')
    with installed_regular_file(path, entry, message) as stream:
        contents = stream.read().decode('utf-8')
    value = json.loads(contents) if candidate else {'sourceRoot': contents.strip()}
    if not isinstance(value, dict) or not isinstance(value.get('sourceRoot'), str):
        raise ValueError(f'Android site configuration requires a source path: {path}')
    configured = Path(value['sourceRoot'])
    if candidate:
        if configured.name != 'src':
            raise ValueError('Android candidate sourceRoot must select the active src checkout')
        configured = configured.parent
    identity = android_site_identity(configured)
    return (value, identity) if include_config else identity


def android_build_uses_private_inputs(site, source, *, descriptor=None, expected_identity=None):
    """Select private inputs, optionally binding a trusted entry's active checkout.

    Formal callers supply expected_identity independently of the selected paths.
    Local callers may select their own single-account checkout.
    """
    return _android_input_mode(site, source, descriptor, expected_identity)


def _android_input_mode(site, source, descriptor, expected_identity, *, before_lock=False):
    site, source = Path(site), Path(source)
    if site != site.resolve(strict=True) or source.parent != site:
        raise ValueError('Use the physical Android checkout and its original site')
    check_site_lock(site, descriptor)
    if expected_identity is not None:
        entry = source.lstat()
        if (source != site / 'src' or not stat.S_ISDIR(entry.st_mode)
                or _android_checkout_inodes(site.lstat(), entry) != expected_identity):
            raise ValueError('Android checkout differs from the configured site and active source')
        if not before_lock:
            if descriptor is None:
                raise ValueError('Configured Android checkout verification requires a site lock')
            if sys.platform.startswith('linux'):
                site_lock_mode(site, descriptor)
    registration = site_registration(site)
    coordination = site_coordination(site)
    mounts = list(linux_mounts()) if sys.platform.startswith('linux') else []
    require_unmounted_source(source, mounts=mounts)
    require_registered_mount_view(site, site, subtrees=True, mounts=mounts)
    if registration is not None:
        if source.name not in ('src', 'src.next'):
            raise ValueError('Use the administrator-registered Android checkout')
        require_registered_build_uid(site)
        return True

    # #444 replaces this single-account admission when all production
    # entrypoints and their API 2 provider are ready to switch together.
    # The old runner owns both the site and the checkout.
    uid = os.geteuid()
    for directory in {site, source, coordination}:
        entry = directory.lstat()
        if not stat.S_ISDIR(entry.st_mode) or entry.st_uid != uid or entry.st_mode & 0o022:
            raise ValueError(f'Android builds require trusted single-account ownership or protected registration: {directory}')
    trusted_build_directory(site)
    site_entry = site.stat()
    views = [site, *(alias for alias in mount_alias_paths(site, site_entry, mounts)
                     if same_visible_entry(alias, site_entry))]
    if any(os.path.lexists(parent / SITE_REGISTRATION)
           for view in views for parent in (view, *view.parents)):
        raise ValueError('Use the original protected Android site and checkout')
    if site.name.startswith('android-build-') and os.path.lexists(site / 'origin.json'):
        raise ValueError('A private Android job requires its authenticated snapshot context')
    if coordination != site and (coordination.stat().st_mode & 0o077):
        raise ValueError('Restore AEGIS_ANDROID_PRIVATE_BUILD_ROOT or the original private Android site coordination')
    if (os.path.lexists(site / '.aegis-android-sync-architecture')
            or any(os.path.lexists(directory / 'android-build-counter.json')
                   or any(entry.name.startswith('.aegis-private-build-') for entry in directory.iterdir())
                   for directory in {site, coordination})):
        raise ValueError('Android private build state requires protected site registration')
    if os.path.lexists(site / '.aegis-cipd.lock'):
        entry = (site / '.aegis-cipd.lock').lstat()
        if not stat.S_ISREG(entry.st_mode) or entry.st_uid != uid or entry.st_mode & 0o022 or entry.st_nlink != 1:
            raise ValueError('Untrusted single-account Android site lock')
    require_sync_solutions(site, [source.name], mounts=mounts)
    return False


def open_legacy_android_site_lock(site, source, *, expected_identity, exclusive=False):
    """Open or initialize an admitted legacy lock; caller flocks and revalidates."""
    site = Path(site)
    if expected_identity is None:
        raise ValueError('An independently configured Android site is required to initialize its lock')
    if _android_input_mode(site, source, None, expected_identity, before_lock=True):
        raise ValueError('Registered Android sites require their existing lock')
    descriptor = open_site_lock(site, exclusive=exclusive, create=True, creation_mode=0o644)
    try:
        # A competing creator can win the O_EXCL race. Validate the resulting
        # inode and its eligibility before handing the descriptor to the caller.
        if _android_input_mode(site, source, descriptor, expected_identity, before_lock=True):
            raise ValueError('Registered Android sites require their existing lock')
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


ANDROID_ACCESS_INPUTS = ('AegisAccessNotices.txt', 'libaegis_android_access_core.so')


def retire_android_access_inputs(site, source, output):
    """Remove only known Ninja inputs while the caller has exclusive use."""
    parent = source / 'out'
    if output.parent != parent or output.name in ('..', '.aegis-access-input'):
        raise ValueError('Expected a direct Android output under src/out')
    directory = parent / '.aegis-access-input' / output.name
    require_legacy_android_output(site, source, directory, access_inputs=True)
    if output.is_symlink():
        raise ValueError('Expected a physical GN output')
    if not directory.exists():
        return
    for name in ANDROID_ACCESS_INPUTS:
        (directory / name).unlink(missing_ok=True)
    try:
        directory.rmdir()
    except OSError as error:
        if error.errno not in (errno.ENOENT, errno.ENOTEMPTY, errno.EEXIST):
            raise


def require_legacy_android_output(site, source, output, *, access_inputs=False):
    """Check legacy output directories, Ninja graphs and artifacts under the lease."""
    site, source, output = map(Path, (site, source, output))
    parent = source / 'out'
    if (site != site.resolve(strict=True) or source.parent != site
            or output == parent or not output.is_relative_to(parent)
            or '..' in output.parts):
        raise ValueError('Android output must be a physical child of the checkout out directory')
    mounts = list(linux_mounts()) if sys.platform.startswith('linux') else []
    require_sync_solutions(site, [str(output.relative_to(site))], mounts=mounts)
    if access_inputs:
        if output.parent != parent / '.aegis-access-input':
            raise ValueError('Expected an Android Access input directory')
        if any(target == output.parent or target.is_relative_to(output) for _, _, target in mounts):
            raise ValueError('Unexpected mount in Android Access inputs')
    require_registered_mount_view(site, output, subtrees=True, mounts=mounts)
    uid = os.geteuid()
    error = 'Untrusted legacy Android output ownership, permissions or file type'

    def check_directory(path, entry):
        if (not stat.S_ISDIR(entry.st_mode) or entry.st_uid != uid or entry.st_mode & 0o022
                or (sys.platform.startswith('linux') and _android_default_acl_allows_write(path))):
            raise ValueError(f'{error}: {path}')

    # A missing directory is safe to create only through the already checked ancestors.
    source_entry = source.lstat()
    check_directory(source, source_entry)
    path = source
    for part in output.relative_to(source).parts:
        path /= part
        try:
            entry = path.lstat()
        except FileNotFoundError:
            return
        check_directory(path, entry)

    if access_inputs:
        # Ninja can hardlink these files into its output. Only replace or unlink
        # their directory entries, never write through an existing link.
        for name in ANDROID_ACCESS_INPUTS:
            path = output / name
            try:
                entry = path.lstat()
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(entry.st_mode) or entry.st_uid != uid or entry.st_mode & 0o022:
                raise ValueError(f'{error}: {path}')
        return

    hardlinks = {}
    pending = [output]
    while pending:
        with os.scandir(pending.pop()) as entries:
            for entry in entries:
                path = Path(entry.path)
                info = path.lstat()
                if stat.S_ISDIR(info.st_mode):
                    check_directory(path, info)
                    pending.append(path)
                elif stat.S_ISLNK(info.st_mode):
                    if info.st_uid not in (0, uid) or not _android_output_link_stays_inside(path, output):
                        raise ValueError(f'Android output link leaves the checked build tree: {path}')
                elif (not stat.S_ISREG(info.st_mode) or info.st_uid not in (0, uid)
                        or info.st_mode & 0o022 or not info.st_nlink):
                    raise ValueError(f'{error}: {path}')
                elif info.st_nlink > 1:
                    # Chromium's GN copy tool tries ln before falling back to cp.
                    inode = (info.st_dev, info.st_ino)
                    first, expected, count = hardlinks.get(inode, (path, info, 0))
                    if info.st_nlink != expected.st_nlink or count >= info.st_nlink:
                        raise ValueError(f'{error}: changed hardlinks at {path}')
                    hardlinks[inode] = first, expected, count + 1

    missing = {}
    for inode, (path, entry, count) in hardlinks.items():
        if count < entry.st_nlink:
            if entry.st_dev != source_entry.st_dev:
                raise ValueError(f'{error}: unaccounted hardlinks at {path}')
            missing[inode] = entry.st_nlink - count
    if missing:
        _find_legacy_android_source_links(source, source_entry.st_dev, uid, mounts, missing)
    for inode, (path, entry, _) in hardlinks.items():
        current = path.lstat()
        if (inode in missing or not os.path.samestat(entry, current)
                or (entry.st_nlink, entry.st_mode, entry.st_uid) != (current.st_nlink, current.st_mode, current.st_uid)):
            raise ValueError(f'{error}: unaccounted or changed hardlinks at {path}')


def _find_legacy_android_source_links(source, device, uid, mounts, missing):
    """Account for source-to-output copies in one pass through protected source paths."""
    excluded = {os.fspath(source / 'out')}
    excluded.update(os.fspath(target) for _, _, target in mounts if target.is_relative_to(source))
    pending = [source]
    while pending:
        try:
            with os.scandir(pending.pop()) as entries:
                for entry in entries:
                    # Other builds, Git metadata, symlinks and mounted views
                    # cannot supply an independent name in this source tree.
                    if entry.name == '.git' or entry.path in excluded:
                        continue
                    info = entry.stat(follow_symlinks=False)
                    if info.st_dev != device or info.st_uid not in (0, uid) or info.st_mode & 0o022:
                        continue
                    if stat.S_ISDIR(info.st_mode):
                        pending.append(entry.path)
                    elif stat.S_ISREG(info.st_mode):
                        inode = (info.st_dev, info.st_ino)
                        if inode in missing:
                            missing[inode] -= 1
                            if not missing[inode]:
                                del missing[inode]
                                if not missing:
                                    return
        except PermissionError:
            # An unreadable directory cannot prove a source name.
            continue


def _android_output_link_stays_inside(path, output):
    target = Path(os.readlink(path))
    parts = target.parts
    if target.is_absolute():
        return target.is_relative_to(output) and '..' not in parts
    # Apply any leading '..' from the link's physical parent. An upward step
    # after a named component could instead follow that component's symlink.
    up = next((index for index, part in enumerate(parts) if part != '..'), len(parts))
    return up <= len(path.parent.relative_to(output).parts) and '..' not in parts[up:]


def _android_default_acl_allows_write(path):
    acl = posix_acl(path, 'system.posix_acl_default')
    if acl is None:
        return False
    # Linux stores a version word followed by eight-byte (tag, permissions, id)
    # entries. The mask bounds named user/group and owning-group permissions.
    group_class = {2, 4, 8}  # Named user, owning group, named group
    entries = list(struct.iter_unpack('<HHI', acl[4:]))
    writable = {tag for tag, permissions, _ in entries if permissions & 2}
    mask = next((permissions for tag, permissions, _ in entries if tag == 16), 7)
    return 32 in writable or bool(mask & 2 and writable & group_class)


def android_counter_path(site):
    path = site_coordination(site, required=True) / 'android-build-counter.json'
    if path.is_symlink() or not path.is_file() or path.stat().st_nlink != 1:
        raise ValueError('Have the CI administrator provision the Android build-number floor')
    registration = site_registration(site)
    if registration is not None and (path.stat().st_uid != registration['buildUid'] or path.stat().st_mode & 0o022):
        raise ValueError('Android build-number floor must be builder-owned and nonwritable to sync')
    record = json.loads(path.read_bytes())
    if type(record.get('number')) is not int or record['number'] < 0:
        raise ValueError('Invalid Android build-number floor')
    return path


def consume_android_number(site, number, version, run_id, descriptor):
    check_site_lock(site, descriptor)
    site_coordination(site, protected=True)
    path = android_counter_path(site)
    previous = json.loads(path.read_bytes())['number']
    if type(number) is not int or number <= previous:
        raise ValueError('Android build number was already consumed at this registered site')
    fd, temporary = tempfile.mkstemp(prefix='.android-counter-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump({'schemaVersion': 1, 'number': number, 'version': version, 'runId': run_id}, stream)
            stream.flush()
            os.fsync(stream.fileno())
        check_site_lock(site, descriptor)
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.lexists(temporary):
            os.unlink(temporary)


def site_reservation_roots(site, *, android=True):
    site = site.resolve(strict=True)
    coordination = site_coordination(site, android=android)
    return (site,) if coordination == site else (site, coordination)


def candidate_lock_path(site, *, android=False):
    """Resolve the common build lock for desktop callers and Android candidates."""
    site = Path(site).resolve(strict=True)
    coordination = site_coordination(site, android=android)
    if coordination != site and os.path.lexists(site / '.aegis-ci-lock'):
        raise ValueError('A legacy Chromium candidate lock is still present')
    return coordination / '.aegis-ci-lock'


def require_unreserved_checkout(site, *, checkout='src', android=True):
    """Call under the site lock before changing the active checkout or its sources."""
    # A non-recursive bind of the entire site still sees these entries even
    # when src/out is on a separate mount. Ignore unrelated run directories.
    for root in site_reservation_roots(site, android=android):
        if os.path.lexists(root / '.aegis-ci-lock'):
            raise ValueError('Another Chromium candidate operation requires its existing checkout lock')
        with os.scandir(root) as markers:
            for marker in markers:
                if marker.name.startswith(RESERVATION_PREFIX):
                    run_id = marker.name[len(RESERVATION_PREFIX):].split('-', 1)[0]
                    raise ValueError(f'Chromium checkout is reserved for Android delivery run {run_id} until retirement')
    # Retain the owned outputs and interrupted cleanup names of older runners.
    run_id = legacy_delivery_run(site / checkout / 'out')
    if run_id is not None:
        raise ValueError(f'Chromium checkout is reserved for Android delivery run {run_id} until retirement')


def legacy_delivery_run(out):
    try:
        entries = os.scandir(out)
    except FileNotFoundError:
        return
    with entries:
        for entry in entries:
            pending = re.fullmatch(r'AegisAndroidDelivery-([1-9][0-9]{0,15})-1', entry.name)
            retiring = re.fullmatch(r'\.AegisAndroidDelivery-([1-9][0-9]{0,15})-1\.retiring-[0-9a-f]{40}', entry.name)
            if pending:
                try:
                    (Path(entry.path) / '.aegis-producer').lstat()
                except FileNotFoundError:
                    continue
            if pending or retiring:
                return (pending or retiring).group(1)


def read_site(site):
    return chromium_site_lock(site, exclusive=False)


def open_site_lock(site, *, exclusive=False, create=False, android=True, creation_mode=None):
    """Open existing locks without O_CREAT (including protected sticky roots)."""
    registration = site_registration(site, android=android)
    lock = site / '.aegis-cipd.lock'
    flags = os.O_NONBLOCK | os.O_NOFOLLOW
    access = os.O_RDWR if exclusive else os.O_RDONLY
    while True:
        try:
            try:
                descriptor = os.open(lock, flags | access)
            except OSError as error:
                if not exclusive or error.errno not in (errno.EACCES, errno.EPERM, errno.EROFS):
                    raise
                # Local flock can succeed on a read-only descriptor. An NFS
                # failure from flock itself must propagate to the caller.
                descriptor = os.open(lock, flags | os.O_RDONLY)
            break
        except FileNotFoundError as error:
            if not create or registration is not None:
                raise ValueError(f'Have the sync account provision the Chromium site lock: {lock}') from error
            if site_registration(site, android=android) is not None:
                raise ValueError('Registered Chromium site requires its existing lock')
            if creation_mode is None:
                # Even a generic fetch can bootstrap a future Android site.
                # Keep group access for sites using distinct desktop accounts.
                owner = site.stat().st_uid
                try:
                    source_owner = (site / 'src').lstat().st_uid
                except FileNotFoundError:
                    source_owner = owner
                creation_mode = 0o644 if owner == source_owner == os.geteuid() else 0o666
            try:
                descriptor = os.open(lock, flags | access | os.O_CREAT | os.O_EXCL, creation_mode)
                break
            except FileExistsError:
                continue
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ValueError(f'Invalid Chromium site lock: {lock}')
        check_site_lock(site, descriptor, android=android)
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def site_lock_mode(site, descriptor):
    """Observe an inherited Linux flock without acquiring or converting it."""
    if descriptor is None or not sys.platform.startswith('linux'):
        raise ValueError('Private Android identity requires a verifiable Linux site flock')
    check_site_lock(site, descriptor)
    if not stat.S_ISREG(os.fstat(descriptor).st_mode):
        raise ValueError('Invalid inherited Chromium site descriptor')
    with open(f'/proc/self/fdinfo/{descriptor}') as stream:
        modes = [line.split()[4] for line in stream if line.startswith('lock:') and ' FLOCK ' in line]
    if modes not in (['READ'], ['WRITE']):
        raise ValueError('Inherited Chromium site descriptor has no verifiable flock')
    return 'shared' if modes == ['READ'] else 'exclusive'


@contextmanager
def chromium_site_lock(site, *, exclusive, wait_seconds=0, create=True, inspect_git=True,
                       android=True, desktop_output=False):
    # Keep the same lock inode across syncs, including on Linux NFS mounts.
    if os.name != 'posix':
        yield None
        return
    import fcntl
    lock = site / '.aegis-cipd.lock'
    try:
        descriptor = open_site_lock(site, exclusive=exclusive, create=exclusive and create, android=android)
    except ValueError as error:
        if exclusive and not create and isinstance(error.__cause__, FileNotFoundError):
            raise ValueError(f'Use the registered producer site with its existing Chromium lock: {site}') from error
        raise
    except PermissionError as error:
        raise ValueError(f'Chromium site lock requires read access for the verification account: {lock}') from error
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ValueError(f'Invalid Chromium site lock: {lock}')
        mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        deadline = time.monotonic() + wait_seconds
        while True:
            try:
                fcntl.flock(descriptor, mode | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise
                time.sleep(min(1, remaining))
        check_site_lock(site, descriptor, android=android)
        if exclusive:
            require_writable_site(site, inspect_git=inspect_git, desktop_output=desktop_output)
        yield descriptor
    finally:
        os.close(descriptor)


def check_site_lock(site, descriptor, *, android=True):
    site_registration(site, android=android)
    if descriptor is None:
        return
    site = site.resolve(strict=True)
    lock = site / '.aegis-cipd.lock'
    require_registered_mount_view(site, lock)
    try:
        current = os.path.samestat(os.fstat(descriptor), lock.lstat())
    except FileNotFoundError:
        current = False
    if not current:
        raise ValueError(f'Chromium site lock changed during verification: {lock}')


def staging_space(path, reserve, size=0, *, entries=0):
    if reserve is None:
        return
    block = os.statvfs(path).f_frsize
    require_free_space(path, reserve, incoming=((size + block - 1) // block + entries) * block)


def private_member(root, relative, *, reserve=None):
    dest = root / relative
    if dest.parent.resolve() != dest.parent:
        raise ValueError(f'Redirected private tool path: {dest}')
    missing = []
    parent = dest.parent
    while not parent.is_dir():
        missing.append(parent)
        parent = parent.parent
    for directory in reversed(missing):
        staging_space(directory.parent, reserve, entries=1)
        directory.mkdir()
    return dest


@contextmanager
def installed_regular_file(path, expected, error):
    if not stat.S_ISREG(expected.st_mode):
        raise ValueError(f'{error}: {path}')
    flags = os.O_RDONLY | getattr(os, 'O_BINARY', 0) | getattr(os, 'O_NONBLOCK', 0) | getattr(os, 'O_NOFOLLOW', 0)
    fd = os.open(path, flags)
    try:
        actual = os.fstat(fd)
        mode_mask = ~0o111 if os.name == 'nt' else -1
        if (not stat.S_ISREG(actual.st_mode) or not os.path.samestat(actual, expected) or
                (actual.st_mode & mode_mask, actual.st_size, actual.st_ctime_ns) !=
                (expected.st_mode & mode_mask, expected.st_size, expected.st_ctime_ns)):
            raise ValueError(f'{error}: {path}')
        with os.fdopen(fd, 'rb', closefd=False) as stream:
            yield stream
    finally:
        os.close(fd)


def stage_offline_archive(reference, destination, identity, *, reserve=None):
    metadata = reference.lstat()
    with installed_regular_file(reference, metadata, 'Invalid offline CIPD archive') as stream:
        # Authenticate before consuming job storage. Keep the same descriptor and
        # bound the copy to the observed length even if the store changes.
        expected = base64.urlsafe_b64decode(identity)[:-1]
        if stream_digest(stream, size=metadata.st_size) != expected:
            raise ValueError(f'Archive differs from pinned instance: {reference}')
        stream.seek(0)
        staging_space(destination.parent, reserve, metadata.st_size, entries=1)
        with destination.open('xb', buffering=0) as output:
            if stream_digest(stream, output, size=metadata.st_size,
                             before_write=lambda size: staging_space(destination.parent, reserve, size)) != expected:
                raise ValueError(f'Offline archive changed during copy: {reference}')
        # verify_archive authenticates this completed private copy before extraction.


def verify_archive(archive, directory, pin, output=None, *, reserve=None):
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
                if item.filename.startswith('.cipdpkg/'):
                    continue
                if item.is_dir():
                    if output is not None:
                        dest = private_member(output, relative_path(item.filename[:-1]), reserve=reserve)
                        if dest.is_symlink():
                            raise ValueError(f'Redirected private tool directory: {dest}')
                        if not dest.is_dir():
                            staging_space(dest.parent, reserve, entries=1)
                        dest.mkdir(exist_ok=True)
                    continue
                relative = relative_path(item.filename)
                path = directory / relative
                if relative.as_posix() in checked or path.parent.resolve(strict=True) != path.parent:
                    raise ValueError(f'Duplicate or redirected package path: {path}')
                checked.add(relative.as_posix())
                mode = item.external_attr >> 16
                actual = path.lstat()
                if stat.S_ISLNK(mode):
                    target = os.fsdecode(contents.read(item))
                    if not stat.S_ISLNK(actual.st_mode) or os.readlink(path) != target:
                        raise ValueError(f'Installed package symlink differs: {path}')
                    if os.path.isabs(target) or not path.resolve().is_relative_to(directory):
                        raise ValueError(f'Package symlink points outside its verified directory: {path}')
                    if output is not None:
                        dest = private_member(output, relative, reserve=reserve)
                        staging_space(dest.parent, reserve, len(os.fsencode(target)), entries=1)
                        dest.symlink_to(target)
                    continue
                if not stat.S_ISREG(mode):
                    raise ValueError(f'Unsupported archive member: {relative}')
                execute = 0o111 if mode & stat.S_IXUSR else 0
                if (not stat.S_ISREG(actual.st_mode) or actual.st_mode & (stat.S_ISUID | stat.S_ISGID) or
                        (os.name == 'posix' and stat.S_IMODE(actual.st_mode) != (0o444 | execute)) or actual.st_size != item.file_size or
                        actual.st_mode & 0o111 != execute or (execute and not os.access(path, os.X_OK))):
                    raise ValueError(f'Installed package file type, size or mode differs: {path}')
                dest = private_member(output, relative, reserve=reserve) if output is not None else None
                before_write = None
                if dest is not None:
                    staging_space(dest.parent, reserve, item.file_size, entries=1)
                    before_write = lambda size: staging_space(dest.parent, reserve, size)
                # The authenticated input stream supplies both the digest and the
                # job's independent copy. Mismatches discard the staging tree.
                with (contents.open(item) as expected,
                      installed_regular_file(path, actual, 'Installed package file changed') as installed,
                      dest.open('xb', buffering=0) if dest is not None else nullcontext() as private):
                    if execute and sys.platform.startswith('linux') and 'security.capability' in os.listxattr(installed.fileno()):
                        raise ValueError(f'Installed executable has unexpected Linux file capabilities: {path}')
                    if (stream_digest(expected, private, size=item.file_size, before_write=before_write)
                            != stream_digest(installed, size=item.file_size)):
                        raise ValueError(f'Installed package bytes differ: {path}')
                if dest is not None:
                    dest.chmod(0o444 | execute)
                    if execute and not os.access(dest, os.X_OK):
                        raise ValueError(f'Private tool cannot execute on the snapshot filesystem: {dest}')
            if not checked:
                raise ValueError(f'No payload in pinned package: {package}')
            if 'version_file' in manifest:
                relative = relative_path(manifest['version_file'])
                path = directory / relative
                metadata = path.lstat()
                if (path.parent.resolve(strict=True) != path.parent or not stat.S_ISREG(metadata.st_mode) or
                        relative.as_posix() in checked or (os.name == 'posix' and stat.S_IMODE(metadata.st_mode) != 0o444) or
                        metadata.st_size > 4096):
                    raise ValueError(f'Installed package version file differs: {path}')
                with installed_regular_file(path, metadata, 'Installed package version file differs') as version:
                    data = version.read(4097)
                expected_version = {'package_name': package, 'instance_id': identity}
                try:
                    installed_version = json.loads(data.decode('utf-8'))
                except (UnicodeDecodeError, json.JSONDecodeError) as error:
                    raise ValueError(f'Installed package version file differs: {path}') from error
                if len(data) > 4096 or installed_version != expected_version:
                    raise ValueError(f'Installed package version file differs: {path}')
                if output is not None:
                    dest = private_member(output, relative, reserve=reserve)
                    version_bytes = (json.dumps(expected_version, sort_keys=True) + '\n').encode('utf-8')
                    staging_space(dest.parent, reserve, len(version_bytes), entries=1)
                    with dest.open('xb') as private:
                        private.write(version_bytes)
                    dest.chmod(0o444)
                checked.add(relative.as_posix())
            return checked


def run_tool(argv, *, env=None, raw=False):
    # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit.dangerous-subprocess-use-audit
    return subprocess.run(argv, env=env, check=True, stdout=subprocess.PIPE, text=not raw).stdout  # nosec B603


def read_package_pins(chromium_commit):
    pins = json.loads(PINS.read_text(encoding='utf-8'))
    if chromium_commit != pins.get('chromiumCommit'):
        raise ValueError('No Android CIPD pins for this Chromium commit')
    blob = pins.get('depsBlob')
    if not isinstance(blob, str) or not re.fullmatch(r'[0-9a-f]{40}', blob):
        raise ValueError('Invalid Chromium DEPS blob in Android CIPD pins')
    if not isinstance(pins.get('packages'), dict) or not pins['packages']:
        raise ValueError('No Android CIPD packages')
    dawn_packages = {path for path in pins['packages'] if path.startswith(DAWN + '/')}
    if dawn_packages or 'dawn' in pins:
        dawn = pins.get('dawn')
        if (not isinstance(dawn, dict) or set(dawn) != {'revision', 'depsBlob'}
                or any(not isinstance(value, str) or not re.fullmatch(r'[0-9a-f]{40}', value)
                       for value in dawn.values())):
            raise ValueError('Invalid Dawn revision or DEPS blob in Android CIPD pins')
        if dawn_packages != DAWN_GO_DIRECTORIES:
            raise ValueError('Android CIPD pins require both Dawn Linux Go packages')
    has_tags = False
    for directory, packages in pins['packages'].items():
        if not relative_path(directory).relative_to('src').parts or not isinstance(packages, list) or not packages:
            raise ValueError(f'Invalid CIPD package directory: {directory}')
        for pin in packages:
            identity = pin.get('instance_id') if isinstance(pin, dict) else None
            # 32 digest bytes and the SHA-256 algorithm byte encode to 44
            # base64url characters, without padding.
            if (not isinstance(identity, str) or not re.fullmatch(r'[A-Za-z0-9_-]{44}', identity)
                    or base64.urlsafe_b64decode(identity)[-1] != 2):
                raise ValueError(f'Invalid CIPD SHA-256 instance ID: {directory}')
            version = pin.get('version')
            if not isinstance(version, str) or not version:
                raise ValueError(f'Missing CIPD version selector: {directory}')
            if re.fullmatch(r'(?:[A-Za-z0-9_-]{44}|[a-fA-F0-9]{40})', version) and version != identity:
                raise ValueError(f'Immutable CIPD version differs from its instance ID: {directory}')
            has_tags |= version != identity
    resolution_digest = pins.get('resolvedVersionsSha256')
    if has_tags and (not isinstance(resolution_digest, str) or not re.fullmatch(r'[0-9a-f]{64}', resolution_digest)):
        raise ValueError('Invalid offline CIPD resolution digest in Android tool pins')
    return pins


def required_packages(pins, profile):
    if profile not in ('apk', 'internal', 'aab'):
        raise ValueError(f'Unknown Android build profile: {profile}')
    inputs = json.loads(BUILD_INPUTS.read_text(encoding='utf-8'))
    selected = {}
    for path, names in inputs.items():
        if (path == BUNDLETOOLS and profile != 'aab') or (path in INSTRUMENTATION_TOOLS and profile != 'internal'):
            continue
        pins_for_dir = pins['packages'].get(path, [])
        if not names or sorted(row['package'] for row in pins_for_dir) != sorted(names):
            raise ValueError(f'Incomplete Android CIPD package pins: {path}')
        selected[path] = pins_for_dir
    if set(pins['packages']) - set(inputs):
        raise ValueError('Android CIPD pins contain an undeclared package directory')
    if 'dawn' in pins and not DAWN_GO_DIRECTORIES <= selected.keys():
        raise ValueError('Android build profiles require both Dawn Linux Go packages')
    return selected


def trusted_build_directory(path):
    parent = path.resolve(strict=True)
    if os.name == 'posix':
        # Walk from the filesystem root so an untrusted parent cannot replace
        # a directory whose ownership or sticky bit we have already checked.
        for directory in (*reversed(parent.parents), parent):
            entry = directory.lstat()
            if (not stat.S_ISDIR(entry.st_mode) or entry.st_uid not in (0, os.geteuid()) or
                    (entry.st_mode & 0o022 and not entry.st_mode & stat.S_ISVTX)):
                raise ValueError(f'Untrusted tool snapshot directory: {directory}')
    return parent


def verified_sync_site(path):
    """Validate the sync writer and retain its site/registration identity."""
    site = Path(path).resolve(strict=True)
    if Path(path) != site:
        raise ValueError('Verified sync requires an absolute Chromium site path without symlinks')
    registration = site_registration(site)
    if registration is None:
        trusted_build_directory(site)
        info = site.stat()
        if info.st_uid != os.geteuid() or info.st_mode & 0o022:
            raise ValueError(f'Verified sync requires exclusive write access for the sync account: {site}')
    else:
        if os.geteuid() != registration['syncUid']:
            raise ValueError('Verified sync requires the administrator-registered sync UID')
        site_coordination(site, protected=True)
    info = site.stat()
    identity = {'path': str(site), 'site': [info.st_dev, info.st_ino], 'registration': registration}
    if registration is not None:
        metadata = (site / SITE_REGISTRATION).lstat()
        identity['registrationFile'] = [metadata.st_dev, metadata.st_ino, metadata.st_ctime_ns]
    return identity


def private_job_directory(snapshot_parent):
    parent = snapshot_parent.resolve(strict=True)
    info = parent.stat()
    if (not stat.S_ISDIR(info.st_mode) or
            (os.name == 'posix' and (info.st_uid != os.geteuid() or info.st_mode & 0o077))):
        raise ValueError('Use a private job directory for tool snapshots')
    return trusted_build_directory(parent)


def registered_source_identity(source, site):
    registered = site / 'src'
    require_unmounted_source(registered)
    message = f'Chromium source {source} does not name the registered CIPD source {registered}'
    try:
        identity = registered.lstat()
        supplied = source.lstat()
    except FileNotFoundError as error:
        raise ValueError(message) from error
    if not stat.S_ISDIR(identity.st_mode) or not os.path.samestat(identity, supplied):
        raise ValueError(message)
    return identity


def verify(source, profile, chromium_commit, *, expected_head, snapshot_parent, archives=None, site_root=None):
    source = source.resolve(strict=True)
    if site_root is None:
        require_unmounted_source(source)
    pins = read_package_pins(chromium_commit)
    git = shutil.which('git')
    configured_client = os.environ.get('CUSTOM_CIPD_CLIENT')
    if configured_client or archives is not None:
        client = Path(configured_client or '')
        if not (client.is_absolute() and client.is_file() and os.access(client, os.X_OK)):
            raise ValueError('Set CUSTOM_CIPD_CLIENT to the absolute path of the provisioned CIPD executable')
        cipd = str(client.resolve(strict=True))
    else:
        cipd = shutil.which('cipd')
    if not git or not cipd:
        raise ValueError('Android package verification requires Git and a CIPD client')
    site = site_root.resolve(strict=True) if site_root is not None else source.parent
    parent = private_job_directory(snapshot_parent)
    with read_site(site) as site_lock:
        require_external_snapshot(parent, site, source)
        identity = registered_source_identity(source, site)
        required = required_packages(pins, profile)
        inputs = [site / 'src/.git', site / 'src/DEPS', site / '.cipd', *(site / subdir for subdir in required)]
        if 'dawn' in pins:
            inputs.extend((site / DAWN / '.git', site / DAWN / 'DEPS'))
        require_registered_mount_view(site, *inputs, subtrees=True)
        # Rename only the verified tree into place. TemporaryDirectory removes
        # partial output on errors, including interruption during a package copy.
        with tempfile.TemporaryDirectory(prefix='aegis-tools-', dir=parent) as job:
            staging = Path(job) / 'staging'
            staging.mkdir(mode=0o700)
            receipt = verify_installation(source, site, profile, chromium_commit, expected_head, pins,
                                          required, archives, git, cipd, staging)
            if not os.path.samestat(identity, registered_source_identity(source, site)):
                raise ValueError('Registered CIPD source changed during verification')
            root = Path(job).with_suffix('.verified')
            check_site_lock(site, site_lock)
            require_external_snapshot(parent, site, source)
            require_registered_mount_view(site, *inputs, subtrees=True)
            staging.rename(root)
            return {**receipt, 'toolRoot': str(root)}


def protected_git_config(source, git, git_env, name, *options):
    # Read operator config outside any checkout without Git repository selectors.
    env = dict(git_env)
    for key, value in os.environ.items():
        if key in ('GIT_CONFIG_GLOBAL', 'GIT_CONFIG_SYSTEM'):
            env[key] = str(Path(value).absolute()) if value else value
        elif (key in ('GIT_CONFIG_COUNT', 'GIT_CONFIG_NOSYSTEM', 'GIT_CONFIG_PARAMETERS') or
              re.fullmatch(r'GIT_CONFIG_(?:KEY|VALUE)_\d+', key)):
            env[key] = value
    command = [git, '--no-pager', '-C', source.anchor, 'config', '--includes',
               '--show-scope', '--null', *options, '--get-all', name]
    try:
        fields = run_tool(command, env=env).removesuffix('\0').split('\0')
    except subprocess.CalledProcessError as error:
        if error.returncode != 1:
            raise
        return ()
    return zip(fields[::2], fields[1::2], strict=True)


def scoped_git_trust(source, git, git_env):
    args = ['-c', 'safe.directory=']
    # Honor resets in protected-config order. Rebuild a grant for this path
    # only, so an inherited wildcard cannot undo a job's explicit reset.
    trusted = False
    for scope, value in protected_git_config(source, git, git_env, 'safe.directory', '--type=path'):
        if scope not in ('system', 'global', 'command'):
            continue
        if not value:
            trusted = False
        elif Path(value).is_absolute() and Path(value) == source:
            trusted = True
    if trusted:
        args.extend(['-c', f'safe.directory={source.as_posix()}'])
    return args


def check_deps_selectors(contents, required, *, dawn_revision=None, relative_to=None):
    """Read selected package declarations without evaluating a DEPS file."""
    label = 'Dawn DEPS' if relative_to == DAWN else 'Chromium DEPS'

    def fields(node):
        if not isinstance(node, ast.Dict):
            raise ValueError(f'Expected a dictionary in {label}')
        return {ast.literal_eval(key): value for key, value in zip(node.keys, node.values, strict=True)}

    assignments = {stmt.targets[0].id: stmt.value for stmt in ast.parse(contents).body
                   if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name)}
    variables = fields(assignments['vars']) if 'vars' in assignments else {}
    deps = fields(assignments.get('deps'))

    def string(node):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            return string(node.left) + string(node.right)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and len(node.args) == 1 and not node.keywords:
            value = ast.literal_eval(node.args[0])
            if node.func.id == 'Var' and isinstance(value, str) and value in variables:
                return string(variables[value])
            if node.func.id == 'Str' and isinstance(value, str):
                return value
        raise ValueError(f'Unsupported selector expression in {label}')

    if dawn_revision is not None:
        recursive = assignments.get('recursedeps')
        if (DAWN not in deps or not string(deps[DAWN]).endswith('@' + dawn_revision)
                or not isinstance(recursive, ast.List) or DAWN not in ast.literal_eval(recursive)):
            raise ValueError('Chromium DEPS does not pin and recurse into the selected Dawn revision')
    if relative_to is not None:
        relative = assignments.get('use_relative_paths')
        if not isinstance(relative, ast.Constant) or relative.value is not True:
            raise ValueError(f'Expected relative package paths in {label}')

    for path, pins in required.items():
        key = str(relative_path(path).relative_to(relative_to)) if relative_to is not None else path
        if key not in deps:
            raise ValueError(f'Missing CIPD path in {label}: {path}')
        entry = fields(deps[key])
        packages = entry.get('packages')
        if string(entry.get('dep_type')) != 'cipd' or not isinstance(packages, ast.List):
            raise ValueError(f'Expected CIPD packages in {label}: {path}')
        selectors = []
        for package in packages.elts:
            row = fields(package)
            name = string(row.get('package'))
            if relative_to is None:
                for placeholder, value in (('platform', 'linux-amd64'), ('arch', 'amd64'), ('os', 'linux')):
                    name = name.replace('${{' + placeholder + '}}', value)
            selectors.append((name, string(row.get('version'))))
        if sorted(selectors) != sorted((pin['package'], pin['version']) for pin in pins):
            raise ValueError(f'Android package selectors differ from {label}: {path}')


def check_offline_resolutions(record, pins, required, *, complete=False):
    tagged = [(row['package'], row['version'], row['instance_id'])
              for rows in required.values() for row in rows if row['version'] != row['instance_id']]
    if not tagged and not complete:
        return
    # This is the output of CIPD's online ensure-file-resolve for the pinned tool set.
    limit = 1024 * 1024
    metadata = record.lstat()
    if metadata.st_size > limit:
        raise ValueError('Offline CIPD resolution file is too large')
    with installed_regular_file(record, metadata, 'Invalid offline CIPD resolution file') as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError('Offline CIPD resolution file is too large')
    if hashlib.sha256(data).hexdigest() != pins.get('resolvedVersionsSha256'):
        raise ValueError('Offline CIPD resolution file differs from the pinned digest')
    lines = [line.strip() for line in data.decode('utf-8').splitlines()
             if line.strip() and not line.startswith('#')]
    if len(lines) % 3:
        raise ValueError('Incomplete offline CIPD resolution record')
    resolved = {}
    for index in range(0, len(lines), 3):
        name, selector, identity = lines[index:index + 3]
        if (name, selector) in resolved:
            raise ValueError('Duplicate entry in offline CIPD resolution file')
        resolved[name, selector] = identity
    if complete and resolved.keys() != {(name, version) for name, version, _ in tagged}:
        raise ValueError('Committed CIPD resolution selectors differ from Android tool pins')
    if any(resolved.get((name, version)) != identity for name, version, identity in tagged):
        raise ValueError('Offline CIPD tag resolution differs from the pinned instance')


def source_git_command(source, git, *, trust_parent=None):
    git_env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}

    git_env['GIT_NO_LAZY_FETCH'] = '1'
    git_env['GIT_ALLOW_PROTOCOL'] = ''
    git_env['GIT_GRAFT_FILE'] = os.devnull
    git_env['GIT_OPTIONAL_LOCKS'] = '0'
    trust = scoped_git_trust(source, git, git_env)
    if len(trust) == 2 and trust_parent is not None and len(scoped_git_trust(trust_parent, git, git_env)) > 2:
        trust = ['-c', 'safe.directory=', '-c', f'safe.directory={source.as_posix()}']
    # These read-only queries must not run hooks from a reused checkout, even
    # when the caller's other Git configuration is deliberately isolated.
    git_command = [git, '--no-replace-objects', '-c', f'core.hooksPath={os.devnull}',
                   '-c', 'core.fsmonitor=false', '-c', 'advice.graftFileDeprecated=false',
                   *trust, '-C', str(source)]
    if 'GIT_CONFIG_GLOBAL' in os.environ:
        git_env['GIT_CONFIG_GLOBAL'] = os.devnull
    return git_command, git_env


def source_query(source, git, *, trust_parent=None):
    git_command, git_env = source_git_command(source, git, trust_parent=trust_parent)

    def query(*args, raw=False):
        if raw:
            return run_tool([*git_command, *args], env=git_env, raw=True)
        return run_tool([*git_command, *args], env=git_env).strip()

    if Path(query('rev-parse', '--show-toplevel')).resolve() != source:
        raise ValueError(f'Source must be the Git worktree root: {source}')
    return query


def check_deps_blob(source, query, revisions, blob, project):
    deps = source / 'DEPS'
    if not stat.S_ISREG(deps.lstat().st_mode):
        raise ValueError(f'{project} DEPS must be a regular file')
    for revision in revisions:
        if query('rev-parse', f'{revision}:DEPS') != blob:
            raise ValueError(f'{project} DEPS differs from the Android tool package pins')
    if query('hash-object', '--no-filters', str(deps)) != blob:
        raise ValueError(f'{project} DEPS differs from the Android tool package pins')


def checked_source_head(source, git, chromium_commit, pins, required=None):
    query = source_query(source, git)
    head = query('rev-parse', '--verify', 'HEAD^{commit}')
    try:
        query('merge-base', '--is-ancestor', chromium_commit, head)
    except subprocess.CalledProcessError as error:
        if error.returncode != 1:
            raise
        raise ValueError('Chromium checkout does not descend from the pinned commit') from error
    revisions = (chromium_commit,) if head == chromium_commit else (chromium_commit, head)
    deps_blob = pins['depsBlob']
    check_deps_blob(source, query, revisions, deps_blob, 'Chromium')
    dawn = pins.get('dawn')
    if dawn is not None:
        dawn_revision = dawn['revision']
        dawn_relative = DAWN.removeprefix('src/')
        for revision in revisions:
            if query('ls-tree', revision, '--', dawn_relative) != f'160000 commit {dawn_revision}\t{dawn_relative}':
                raise ValueError('Chromium Dawn gitlink differs from the pinned Dawn revision')
        dawn_root = source / dawn_relative
        if dawn_root.resolve(strict=True) != dawn_root:
            raise ValueError('Dawn checkout must be a physical directory')
        dawn_query = source_query(dawn_root, git, trust_parent=source)
        if dawn_query('rev-parse', '--verify', 'HEAD^{commit}') != dawn_revision:
            raise ValueError('Dawn HEAD differs from the pinned Dawn revision')
        check_deps_blob(dawn_root, dawn_query, (dawn_revision,), dawn['depsBlob'], 'Dawn')
    if required is not None and dawn is None:
        check_deps_selectors(query('cat-file', 'blob', deps_blob), required)
    elif required is not None:
        top_level = {path: rows for path, rows in required.items() if path not in DAWN_GO_DIRECTORIES}
        check_deps_selectors(query('cat-file', 'blob', deps_blob), top_level, dawn_revision=dawn_revision)
        recursive = {path: required[path] for path in DAWN_GO_DIRECTORIES}
        check_deps_selectors(dawn_query('cat-file', 'blob', dawn['depsBlob']), recursive, relative_to=DAWN)
    return head


def check_registered_package_view(source, site, snapshots):
    registered = site / 'src'
    if source != registered:
        for subdir, before in snapshots.items():
            try:
                view = directory_snapshot(package_directory(registered, subdir))
            except (FileNotFoundError, NotADirectoryError) as error:
                raise ValueError(f'CIPD package view differs from the registered site: {subdir}') from error
            if view != before:
                raise ValueError(f'CIPD package view differs from the registered site: {subdir}')


def run_staging_tool(argv, output, reserve):
    if reserve is None:
        run_tool(argv)
        return
    # CIPD writes its inventory or fetched archive directly. Bound that
    # child-side write before execution, and check the remaining floor after it.
    import resource
    parent = output.parent
    block = os.statvfs(parent).f_frsize
    limit = (shutil.disk_usage(parent).free - reserve) // block * block - block
    if limit <= 0:
        raise ValueError(f'Private Android storage lacks its free-space reserve: {parent}')

    def limit_output():
        soft, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
        limit_for_child = limit if soft == resource.RLIM_INFINITY else min(limit, soft)
        resource.setrlimit(resource.RLIMIT_FSIZE, (limit_for_child, hard))

    subprocess.run(argv, env=dict(os.environ, TMPDIR=str(parent)), check=True,
                   stdout=subprocess.PIPE, preexec_fn=limit_output)
    require_free_space(parent, reserve)


def _tracked_cipd_subdir_entries(source, git, source_head, subdir, directory):
    if not subdir.startswith('src/') or not (source / '.git').exists():
        return None
    rel_prefix = subdir.removeprefix('src/')
    query = source_query(source, git)
    raw_tree = query('ls-tree', '-rz', source_head, '--', rel_prefix, raw=True)
    tracked_files = set()
    tracked_dirs = set()
    with ExitStack() as stack:
        crlf_query = None
        for row in (item for item in raw_tree.split(b'\0') if item):
            meta, rel_bytes = row.split(b'\t', 1)
            mode, kind, oid = meta.split()
            full_rel = os.fsdecode(rel_bytes)
            if kind != b'blob' or not full_rel.startswith(rel_prefix + '/'):
                return None
            sub_rel = Path(full_rel).relative_to(rel_prefix).as_posix()
            disk_path = directory / sub_rel
            try:
                st = disk_path.lstat()
            except OSError:
                return None
            expected_blob = query('cat-file', 'blob', oid.decode('ascii'), raw=True)
            if mode == b'120000':
                if not stat.S_ISLNK(st.st_mode) or os.fsencode(os.readlink(disk_path)) != expected_blob:
                    return None
            elif mode in (b'100644', b'100755'):
                if not stat.S_ISREG(st.st_mode) or bool(st.st_mode & stat.S_IXUSR) != (mode == b'100755'):
                    return None
                with installed_regular_file(disk_path, st, 'Modified tracked file in CIPD directory') as stream:
                    actual_bytes = stream.read()
                if actual_bytes != expected_blob:
                    if crlf_query is None:
                        crlf_query = stack.enter_context(committed_git_query(query, source_head))
                    expanded = committed_crlf_bytes(crlf_query, full_rel, oid)
                    if expanded is None or actual_bytes != expanded:
                        return None
            else:
                return None
            tracked_files.add(sub_rel)
            for parent in Path(sub_rel).parents:
                parent_str = parent.as_posix()
                if parent_str != '.':
                    tracked_dirs.add(parent_str)
    return tracked_files, tracked_dirs


def verify_installation(source, site, profile, chromium_commit, expected_head, pins, required,
                        archives, git, cipd, staging, *, reserve=None):
    dawn_inputs = (site / DAWN / '.git', site / DAWN / 'DEPS') if 'dawn' in pins else ()
    if dawn_inputs:
        require_registered_mount_view(site, *dawn_inputs, subtrees=True)
    source_head = checked_source_head(source, git, chromium_commit, pins, required)
    if source_head != expected_head:
        raise ValueError('Chromium HEAD differs from the source verification result')
    registered_source = site / 'src'

    def check_registered_head():
        # A non-recursive bind may hide mounts below the identical src inode.
        if source != registered_source and checked_source_head(
                registered_source, git, chromium_commit, pins) != source_head:
            raise ValueError('Registered Chromium HEAD differs from the selected source')

    check_registered_head()
    if archives is not None:
        check_offline_resolutions(archives / 'resolved-versions.txt', pins, required)
    snapshots = {subdir: directory_snapshot(package_directory(source, subdir)) for subdir in required}
    check_registered_package_view(source, site, snapshots)
    staging_space(staging.parent, reserve, entries=1)
    with tempfile.TemporaryDirectory(prefix='aegis-cipd-', dir=staging.parent) as temp:
        temp = Path(temp)
        inventory = temp / 'installed.json'
        inventory_command = [cipd, 'installed', '-root', str(site), '-json-output', str(inventory)]
        run_staging_tool(inventory_command, inventory, reserve)
        registered = json.loads(inventory.read_text(encoding='utf-8'))['result']
        receipt = []
        staged_files = {}
        for subdir, pins_for_dir in sorted(required.items()):
            directory = package_directory(source, subdir)
            actual = sorted((row['pin']['package'], row['pin']['instance_id']) for row in registered.get(subdir, []))
            expected = sorted((pin['package'], pin['instance_id']) for pin in pins_for_dir)
            if actual != expected:
                raise ValueError(f'Installed CIPD instances differ from Chromium DEPS: {directory}')
            expected_files = set()
            for pin in pins_for_dir:
                identity = pin['instance_id']
                archive = temp / 'reference.cipd'
                if archives is None:
                    run_staging_tool([cipd, 'pkg-fetch', pin['package'], '-version', pin['version'],
                                      '-out', str(archive)], archive, reserve)
                else:
                    stage_offline_archive(archives / (identity + '.cipd'), archive, identity, reserve=reserve)
                budget = {'reserve': reserve} if reserve is not None else {}
                files = verify_archive(archive, directory, pin, staging / subdir, **budget)
                expected_files.update(files)
                receipt.append({'directory': subdir, 'package': pin['package'], 'instance': identity, 'files': len(files)})
                archive.unlink()
            staged_files[subdir] = (directory, expected_files)

        # A selected directory may contain another selected package. Compare
        # against the complete private tree, including every staged child.
        for subdir, (directory, expected_files) in staged_files.items():
            private_dir = staging / subdir
            for name in expected_files:
                private = private_dir / name
                if private.is_symlink() and not private.resolve().is_relative_to(private_dir):
                    raise ValueError(f'Package symlink leaves its private copy: {private}')
            # The private tree contains archive directories and all implicit
            # parents, including those introduced by generated version files.
            # An extra installed directory can resolve an otherwise dangling link.
            installed = snapshots[subdir]
            private_entries = directory_snapshot(private_dir)
            inventory_ok = (
                private_entries.keys() <= installed.keys()
                and all(stat.S_IFMT(entry[2]) == stat.S_IFMT(installed[name][2])
                        for name, entry in private_entries.items())
            )
            if inventory_ok and private_entries.keys() != installed.keys():
                tracked = _tracked_cipd_subdir_entries(source, git, source_head, subdir, directory)
                if tracked is None:
                    inventory_ok = False
                else:
                    tracked_files, tracked_dirs = tracked
                    extra = installed.keys() - private_entries.keys()
                    expected_extra = tracked_files | (tracked_dirs - private_entries.keys())
                    inventory_ok = (
                        not (tracked_files & private_entries.keys())
                        and extra == expected_extra
                        and all(stat.S_ISDIR(installed[d][2]) for d in (tracked_dirs - private_entries.keys()))
                    )
            if not inventory_ok:
                raise ValueError(f'Unexpected installed package inventory: {directory}')
        # Raw CIPD clients can run outside the sync wrapper. Detect changes across the whole scan.
        for subdir, before in snapshots.items():
            if before != directory_snapshot(package_directory(source, subdir)):
                raise ValueError(f'Android CIPD installation changed during verification: {subdir}')
        if reserve is not None:
            inventory.unlink()
        run_staging_tool(inventory_command, inventory, reserve)
        final = json.loads(inventory.read_text(encoding='utf-8'))['result']
        if any(registered.get(subdir) != final.get(subdir) for subdir in required):
            raise ValueError('Android CIPD registration changed during verification')
    check_registered_package_view(source, site, snapshots)
    encoded = json.dumps(receipt, sort_keys=True, separators=(',', ':')).encode()
    if checked_source_head(source, git, chromium_commit, pins) != source_head:
        raise ValueError('Chromium HEAD changed during verification')
    check_registered_head()
    if dawn_inputs:
        require_registered_mount_view(site, *dawn_inputs, subtrees=True)
    return {'receiptKind': 'tool-inventory', 'chromiumCommit': chromium_commit, 'sourceHead': source_head,
            'profile': profile, 'packages': receipt, 'verifiedCipdSha256': hashlib.sha256(encoded).hexdigest()}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--chromium-commit', required=True)
    parser.add_argument('--source-head', required=True, help='Exact Chromium sourceHead from source verification')
    parser.add_argument('--profile', choices=['apk', 'internal', 'aab'], required=True)
    parser.add_argument('--site-root', type=Path, help='gclient site whose src names the source directory')
    parser.add_argument('--snapshot-parent', type=Path, required=True, help='Private job directory for the verified tool tree')
    parser.add_argument('--archives', type=Path, help='Read <instance-id>.cipd files from an offline reference store')
    args = parser.parse_args()
    print(json.dumps(verify(args.source, args.profile, args.chromium_commit, archives=args.archives, site_root=args.site_root,
                            snapshot_parent=args.snapshot_parent, expected_head=args.source_head), indent=2))
