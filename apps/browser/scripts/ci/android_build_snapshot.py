"""Copy Android build inputs into storage owned exclusively by the build account."""
from pathlib import Path
import errno
import os
import json
import hashlib
import re
import shutil
import stat
import subprocess
import tempfile
import argparse
import runpy
import sys

if __package__:
    from .android_cipd import private_job_directory, require_external_snapshot, source_git_command, source_query
    from .android_cipd import check_site_lock, site_lock_mode, trusted_build_directory
    from .android_cipd import read_package_pins, require_free_space, required_packages, verify_installation
    from .android_cipd import private_member, site_coordination, site_coordination_id, staging_space
    from .android_cipd import require_registered_mount_view, require_sync_solutions
else:
    from android_cipd import private_job_directory, require_external_snapshot, source_git_command, source_query
    from android_cipd import check_site_lock, site_lock_mode, trusted_build_directory
    from android_cipd import read_package_pins, require_free_space, required_packages, verify_installation
    from android_cipd import private_member, site_coordination, site_coordination_id, staging_space
    from android_cipd import require_registered_mount_view, require_sync_solutions


def git_environment():
    environment = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
    environment.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull,
                       GIT_NO_LAZY_FETCH='1', GIT_ALLOW_PROTOCOL='', GIT_TERMINAL_PROMPT='0')
    return environment


def snapshot_git(repository, *arguments, input=None):
    return subprocess.check_output(
        ['git', '--no-replace-objects', '-c', f'core.hooksPath={os.devnull}',
         '-c', 'core.fsmonitor=false', '-C', str(repository), *arguments],
        input=input, env=git_environment())


def trusted_program(path):
    target = Path(path).resolve(strict=True)
    trusted_build_directory(target.parent)
    metadata = target.stat()
    if (not stat.S_ISREG(metadata.st_mode) or metadata.st_uid not in (0, os.geteuid())
            or metadata.st_mode & 0o022):
        raise ValueError(f'Build driver is writable by another account: {target}')
    return str(target)


def copy_regular(source, destination, *, reserve=0):
    """Read through a descriptor, without following an installed file link."""
    descriptor = os.open(source, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(descriptor, 'rb') as incoming:
        metadata = os.fstat(incoming.fileno())
        if not stat.S_ISREG(metadata.st_mode):
            raise ValueError(f'Expected a regular snapshot input: {source}')
        require_free_space(destination.parent, reserve, incoming=metadata.st_size)
        with destination.open('xb') as output:
            while block := incoming.read(8 * 1024 * 1024):
                require_free_space(destination.parent, reserve, incoming=len(block))
                output.write(block)
            os.fchmod(output.fileno(), 0o700 if metadata.st_mode & 0o111 else 0o600)


def import_git(source, destination, *, reserve=0, lineage=None):
    # Query object identity with the read-only Git driver. Never import donor
    # configuration, hooks, index flags, replace refs or executable filters.
    query = source_query(source, 'git')
    index_rows = query('-c', 'core.quotePath=true', 'ls-files', '-v').splitlines()
    if any(not row.startswith('H ') for row in index_rows):
        raise ValueError(f'Android source index hides tracked files: {source}')
    head = query('rev-parse', '--verify', 'HEAD^{commit}')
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
    command, env = source_git_command(source, 'git')
    with (pack.open('xb') as stream,
          subprocess.Popen([*command, 'pack-objects', '--stdout', '--no-reuse-delta'],
                           stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env) as process):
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
    return head


def copy_source(source, destination, *, reserve=0, lineages=None):
    destination.mkdir(mode=0o700)
    repositories = []
    pending = [(source, destination)]
    while pending:
        current, target = pending.pop()
        if (current / '.git').exists():
            repositories.append((current, target))
        for member in current.iterdir():
            if member.name == '.git' or (current == source and member.name == 'out'):
                continue
            output = target / member.name
            metadata = member.lstat()
            if stat.S_ISDIR(metadata.st_mode):
                output.mkdir(mode=0o700)
                pending.append((member, output))
            elif stat.S_ISREG(metadata.st_mode):
                copy_regular(member, output, reserve=reserve)
            elif stat.S_ISLNK(metadata.st_mode):
                value = os.readlink(member)
                resolved = (member.parent / value).resolve(strict=False)
                if Path(value).is_absolute() or not resolved.is_relative_to(source):
                    raise ValueError(f'Snapshot input link escapes the source: {member}')
                output.symlink_to(value)
            else:
                raise ValueError(f'Unsupported snapshot input: {member}')
    for donor, private in repositories:
        import_git(donor, private, reserve=reserve, lineage=(lineages or {}).get(donor))


def private_git_lineages(source, admission):
    base = admission['chromiumBase']
    v8_base = source_query(source, 'git')('rev-parse', '--verify', base + ':v8')
    if admission['donorHead'] == base and admission['donorV8Head'] == v8_base:
        return {}
    browser = Path(__file__).resolve().parents[2]
    pin = json.loads((browser / 'ci-pins/android.json').read_bytes())
    patches = (browser / pin['patchDirectory']).resolve(strict=True)
    if not patches.is_relative_to(browser):
        raise ValueError('Android patches must be inside the browser directory')
    return {source: (base, patches), source / 'v8': (v8_base, patches / 'v8')}


def create_snapshot(site, parent, *, minimum_free_gib=80, admission=None, descriptor=8):
    """Return a retained private copy. Callers must verify it before compiling."""
    site = Path(site).resolve(strict=True)
    driver = preflight_private_build()
    validate_sync_admission(site, admission, current_product_commit(driver))
    if receipt_digest(admit_registered_sync(site, descriptor, driver)) != receipt_digest(admission):
        raise ValueError('Private copying requires the provider-authenticated sync admission')
    parent = private_job_directory(Path(parent))
    if type(minimum_free_gib) is not int or minimum_free_gib < 0:
        raise ValueError('Private Android free-space reserve must be a nonnegative GiB count')
    reserve = minimum_free_gib * 1024**3
    require_free_space(parent, reserve)
    source = site / 'src'
    if source.is_symlink() or not source.is_dir():
        raise ValueError('Private builds require the physical registered source directory')
    require_external_snapshot(parent, site, source)
    if os.name != 'posix' or os.geteuid() == 0 or source.stat().st_uid == os.geteuid():
        raise ValueError('Private builds require distinct maintenance and unprivileged build accounts')
    source_identity = source.stat()
    donor_head = source_query(source, 'git')('rev-parse', '--verify', 'HEAD^{commit}')
    lineages = private_git_lineages(source, admission)
    job = Path(tempfile.mkdtemp(prefix='android-build-', dir=parent))
    # Keep failed copies for diagnosis. A job becomes usable only after the
    # caller verifies its complete source and tool receipts.
    copy_source(source, job / 'src', reserve=reserve, lineages=lineages)
    copy_regular(site / '.gclient', job / '.gclient', reserve=reserve)
    if not os.path.samestat(source_identity, source.stat()):
        raise ValueError('Registered source changed during private copying')
    state = {'site': str(site), 'sourceDevice': source_identity.st_dev,
             'sourceInode': source_identity.st_ino, 'donorHead': donor_head,
             'minimumFreeGiB': minimum_free_gib}
    validate_sync_admission(site, admission, current_product_commit(driver))
    check_site_lock(site, descriptor)
    if donor_head != admission['donorHead']:
        raise ValueError('The registered donor HEAD changed before copying')
    if (snapshot_git(job / 'src', 'rev-parse', 'HEAD').decode().strip() != admission['donorHead']
            or snapshot_git(job / 'src/v8', 'rev-parse', 'HEAD').decode().strip() != admission['donorV8Head']
            or hashlib.sha256((job / '.gclient').read_bytes()).hexdigest() != admission['gclientSha256']):
        raise ValueError('Private copying did not preserve the admitted donor and configuration')
    state['syncAdmission'] = admission
    private = (job / 'src').stat()
    state.update(privateSourceDevice=private.st_dev, privateSourceInode=private.st_ino)
    descriptor = os.open(job / 'origin.json', os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, 'w', encoding='utf-8') as stream:
        os.fchmod(stream.fileno(), 0o600)
        json.dump(state, stream)
        stream.flush()
        os.fsync(stream.fileno())
    flush_directory(job)
    return job


def registry_path(site, output, parent):
    coordination = site_coordination(Path(site))
    if coordination != Path(site):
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
    if (type(record.get('schemaVersion')) is not int or record['schemaVersion'] != 1
            or record.get('outputName') != Path(output).name
            or not isinstance(record.get('privateRoot'), str)
            or not isinstance(record.get('jobName'), str)
            or not re.fullmatch('android-build-[A-Za-z0-9_-]+', record['jobName'])
            or type(record.get('retired')) is not bool
            or ('publication' in record and not isinstance(record['publication'], dict))):
        raise ValueError('Invalid retained private build provenance')
    if not parent:
        raise ValueError('Restore AEGIS_ANDROID_PRIVATE_BUILD_ROOT for this private Android delivery, then retry retirement')
    root = private_job_directory(Path(parent))
    if str(root) != record['privateRoot']:
        raise ValueError('Restore the original AEGIS_ANDROID_PRIVATE_BUILD_ROOT before retirement')
    return record


def private_packaging_required(site, output, parent):
    if private_retirement_preflight(site, output, parent) is not None:
        return True
    # Older interrupted writes may have only an inaccessible private registry
    # entry. A protected producer site must never take the public APK path.
    if not parent and site_coordination(Path(site)) != Path(site).resolve(strict=True):
        raise ValueError('Restore AEGIS_ANDROID_PRIVATE_BUILD_ROOT for protected Android packaging')
    return bool(parent)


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


def finish_private_retirement(site, output):
    path = private_provenance_path(site, output)
    if os.path.lexists(path):
        path.unlink()
        flush_directory(path.parent)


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
    value = {'site': str(site), 'output': str(output), 'job': str(job),
             'privateOutput': str(private_out), 'verified': verified, 'jobName': job.name,
             'siteId': (site_coordination_id(Path(site)) if site_coordination(Path(site)) != Path(site) else None),
             'outputName': relative.as_posix()}
    path = registry_path(site, output, job.parent)
    proof = {'schemaVersion': 1, 'outputName': relative.as_posix(), 'privateRoot': str(job.parent),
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


def resolve_private_identity(site, output, parent, *, descriptor=8):
    """Resolve selectors through live protected provenance, never supplied JSON."""
    held_mode = site_lock_mode(site, descriptor)  # Inspect only; never convert the lease.
    # Identity callers must use the stable selector passed to the registry.
    output = private_output_selector(site, site / 'src', output)
    site_coordination(site, required=True, protected=True)
    record = retained_snapshot(site, output, parent)
    job = Path(record['job'])
    origin = read_private_context(job)
    inputs = record['verified']
    validate_input_seal(job, origin, inputs, profile='apk')
    if not site.samefile(origin['site']):
        raise ValueError('Private identity belongs to another registered site')
    revalidate_private_inputs(job, inputs, descriptor=descriptor, retained=True)
    current = verify_snapshot_source(job, descriptor=descriptor, retained=True)
    for field in ('platform', 'chromiumBase', 'patchDirectory', 'sourceHead', 'chromiumTree', 'v8Tree'):
        if current.get(field) != inputs.get(field):
            raise ValueError(f'Private identity differs from the sealed source: {field}')
    if site_lock_mode(site, descriptor) != held_mode:
        raise ValueError('Private identity lost its inherited site lease mode')
    return {'source': str(job / 'src'), 'output': record['privateOutput'],
            'verified': current, 'productCommit': inputs['productCommit'],
            'productTree': snapshot_git(Path(__file__).resolve().parents[2], 'rev-parse', 'HEAD^{tree}').decode().strip(),
            'profile': inputs['profile'], 'inputSealSha256': origin['buildInputsSha256']}


def retained_snapshot(site, output, parent, *, retiring_legacy=False):
    """Resolve a build-owned record without trusting public sidecar files."""
    provenance = private_retirement_preflight(site, output, parent)
    if provenance is None and not retiring_legacy:
        raise ValueError('Private Android output requires live retained provenance')
    path = registry_path(site, output, parent)
    if os.path.lexists(path.with_suffix('.retiring.json')) or (provenance and provenance['retired']):
        raise ValueError('Private Android output is being retired')
    publication = provenance.get('publication') if provenance is not None else None
    if publication is not None and not os.path.lexists(path):
        record = publication
    else:
        record = read_private_record(path)
        if publication is not None and record != publication:
            raise ValueError('Private registry differs from the retained job provenance')
    if record.get('siteId') is not None:
        if record['siteId'] != site_coordination_id(Path(site)) or record['outputName'] != Path(output).name:
            raise ValueError('Snapshot record belongs to another site or output')
    elif record['site'] != str(site) or record['output'] != str(output):
        raise ValueError('Snapshot record belongs to another output')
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
    return {**record, 'job': str(job), 'privateOutput': str(private_out)}


def retire_snapshot(site, output, parent, run_id, product_commit, descriptor):
    """Remove only a recorded delivery's authenticated private job, retryably."""
    check_site_lock(site, descriptor)
    parent = private_job_directory(Path(parent))
    path = registry_path(site, output, parent)
    retiring_record = path.with_suffix('.retiring.json')
    proof = {'runId': str(run_id), 'productCommit': product_commit}
    provenance = private_retirement_preflight(site, output, parent)
    if not os.path.lexists(path) and not os.path.lexists(retiring_record):
        if provenance is None or provenance['retired']:
            return
        if 'publication' not in provenance:
            raise ValueError('Private delivery lacks its retained registry; restore private storage before retrying')
    if retiring_record.exists():
        metadata = retiring_record.lstat()
        if (not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.geteuid()
                or metadata.st_mode & 0o077 or metadata.st_nlink != 1):
            raise ValueError('Invalid private retirement record')
        record = json.loads(retiring_record.read_bytes())
        if record.get('retirement') != proof:
            raise ValueError('Private retirement belongs to another producer')
    else:
        record = retained_snapshot(site, output, parent, retiring_legacy=True)
        marker = Path(record['privateOutput']) / '.aegis-build-owner'
        if marker.is_symlink() or not marker.is_file() or marker.read_text() != f'{run_id}\n{product_commit}\n':
            raise ValueError('Private retirement lacks the matching producer marker')
        record['retirement'] = proof
        temporary_fd, temporary = tempfile.mkstemp(prefix='.retirement-', dir=parent)
        try:
            with os.fdopen(temporary_fd, 'w', encoding='utf-8') as stream:
                json.dump(record, stream)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, retiring_record)
            flush_directory(parent)
        finally:
            if os.path.lexists(temporary):
                os.unlink(temporary)
    name = record.get('jobName')
    if provenance is not None and name != provenance['jobName']:
        raise ValueError('Private registry differs from the retained job provenance')
    if not isinstance(name, str) or not re.fullmatch('android-build-[A-Za-z0-9_-]+', name):
        raise ValueError('Private retirement requires a generated build-job name')
    original, retiring = parent / name, parent / ('.' + name + '.retiring')
    if os.path.lexists(path):
        current = json.loads(path.read_bytes())
        if current.get('jobName') != name:
            raise ValueError('Private build registry changed during retirement')
        path.unlink()
    if os.path.lexists(original):
        private_job_directory(original)
        if os.path.lexists(retiring):
            raise ValueError('Ambiguous private retirement job')
        original.rename(retiring)
    if os.path.lexists(retiring):
        private_job_directory(retiring)
        for folder, directories, _ in os.walk(retiring, followlinks=False):
            folder = Path(folder)
            if folder.lstat().st_uid != os.geteuid():
                raise ValueError('Private retirement encountered another account owner')
            folder.chmod(0o700)
        shutil.rmtree(retiring)
    flush_directory(parent)
    check_site_lock(site, descriptor)
    if provenance is not None:
        write_private_provenance(site, output, {**provenance, 'retired': True})
    retiring_record.unlink()
    flush_directory(parent)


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
    details = (site / 'src').stat()
    if (details.st_dev, details.st_ino) != (origin['sourceDevice'], origin['sourceInode']):
        raise ValueError('Registered source was replaced during private compilation')
    private = Path(source).stat()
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


def validate_snapshot_origin(job, site, origin, admission):
    if (origin.get('site') != str(site) or origin.get('donorHead') != admission['donorHead']
            or any(type(origin.get(name)) is not int or origin[name] != admission[name]
                   for name in ('sourceDevice', 'sourceInode'))):
        raise ValueError('Private snapshot origin differs from the admitted donor')
    private = (job / 'src').lstat()
    if (not stat.S_ISDIR(private.st_mode)
            or any(type(origin.get(name)) is not int or origin[name] != value for name, value in
                   (('privateSourceDevice', private.st_dev), ('privateSourceInode', private.st_ino)))
            or (private.st_dev, private.st_ino) == (admission['sourceDevice'], admission['sourceInode'])):
        raise ValueError('Private snapshot requires its admitted independent source inode')
    config = job / '.gclient'
    if (config.is_symlink() or not config.is_file()
            or hashlib.sha256(config.read_bytes()).hexdigest() != admission['gclientSha256']):
        raise ValueError('Private snapshot configuration differs from the admitted sync')


def validate_input_seal(job, origin, inputs, *, profile=None):
    if not isinstance(inputs, dict) or origin.get('buildInputsSha256') != receipt_digest(inputs):
        raise ValueError('Private input verification seal is inconsistent')
    if (inputs.get('receiptKind') != 'build-inputs' or inputs.get('profile') not in ('apk', 'internal', 'aab')
            or (profile is not None and inputs['profile'] != profile)):
        raise ValueError('Private input verification belongs to another profile or receipt kind')
    for field in ('gitDependenciesSha256', 'verifiedCipdSha256', 'verifiedGcsSha256', 'privateCipdPayloadSha256'):
        if not is_digest(inputs.get(field)):
            raise ValueError(f'Private input verification is missing {field}')
    for field in ('sourceHead', 'chromiumTree', 'v8Tree'):
        if not is_digest(inputs.get(field), 40):
            raise ValueError(f'Private input verification is missing {field}')
    validate_receipt_binding(inputs, origin['syncAdmission'], inputs, job)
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
    driver = runpy.run_path(driver_path)
    methods = ('git', 'admit_android_sync', 'verify_android_private_deps', 'verify_android_private_gcs')
    version = driver.get('ANDROID_PRIVATE_INPUTS_API')
    if type(version) is not int or version != 1 or not all(callable(driver.get(name)) for name in methods):
        raise ValueError('Formal Android builds require the versioned recursive dependency verifier with sync and GCS admission from #444')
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


def current_product_commit(driver):
    browser = Path(__file__).resolve().parents[2]
    commit = driver['git'](browser, 'rev-parse', 'HEAD')
    if not is_digest(commit, 40):
        raise ValueError('Private Android build requires a complete product commit')
    if callable(driver.get('product_status')) and driver['product_status'](browser.parents[1]):
        raise ValueError('Android product files changed during private compilation')
    return commit


def source_identity(job):
    return {'sourceHead': snapshot_git(job / 'src', 'rev-parse', 'HEAD').decode().strip(),
            'chromiumTree': snapshot_git(job / 'src', 'rev-parse', 'HEAD^{tree}').decode().strip(),
            'v8Tree': snapshot_git(job / 'src/v8', 'rev-parse', 'HEAD^{tree}').decode().strip()}


ADMISSION_BINDINGS = ('productCommit', 'siteId', 'chromiumBase', 'donorHead', 'donorV8Head',
                      'sourceDevice', 'sourceInode', 'syncReceiptSha256', 'gclientSha256', 'syncConfigSha256')


def validate_receipt_binding(receipt, admission, verified, job):
    if (not isinstance(receipt, dict) or type(receipt.get('schemaVersion')) is not int
            or receipt['schemaVersion'] != 1):
        raise ValueError('Invalid private Android input receipt')
    private = (job / 'src').stat()
    expected = {**{name: admission[name] for name in ADMISSION_BINDINGS},
                **{name: verified[name] for name in ('sourceHead', 'chromiumTree', 'v8Tree')},
                'privateSourceDevice': private.st_dev, 'privateSourceInode': private.st_ino}
    for name, value in expected.items():
        if type(receipt.get(name)) is not type(value) or receipt[name] != value:
            raise ValueError(f'Private input receipt differs from the admitted {name}')


def validate_sync_admission(site, admission, product_commit, *, retained=False):
    if (not isinstance(admission, dict) or type(admission.get('schemaVersion')) is not int
            or admission['schemaVersion'] != 1):
        raise ValueError('Invalid registered Android sync admission')
    for name in ('productCommit', 'chromiumBase', 'donorHead', 'donorV8Head'):
        if not is_digest(admission.get(name), 40):
            raise ValueError(f'Missing admitted {name}')
    for name in ('syncReceiptSha256', 'gclientSha256', 'syncConfigSha256'):
        if not is_digest(admission.get(name)):
            raise ValueError(f'Missing admitted {name}')
    if (not is_digest(product_commit, 40) or admission['productCommit'] != product_commit
            or admission.get('syncHostCpu') != 'x64' or not is_digest(admission.get('siteId'), 32)
            or admission.get('siteId') != site_coordination_id(site)):
        raise ValueError('Android sync admission differs from this product or site')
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
    for name, field in (('.gclient', 'gclientSha256'),
                        ('.aegis-android-sync-architecture', 'syncReceiptSha256')):
        path = site / name
        if path.is_symlink() or not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != admission[field]:
            raise ValueError(f'Admitted Android sync input changed: {path}')
    for repository, field in ((site / 'src', 'donorHead'), (site / 'src/v8', 'donorV8Head')):
        if source_query(repository, 'git')('rev-parse', '--verify', 'HEAD^{commit}') != admission[field]:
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
            raise ValueError('Invalid pinned GCS compiler object')
        destination = Path(item['destination'])
        if (destination.as_posix() != item['destination'] or destination.is_absolute()
                or len(destination.parts) < 2 or destination.parts[0] != 'src'
                or any(part in ('..', '.git', 'out') for part in destination.parts)
                or any(character in item['destination'] for character in ('\x00', '\n', '\r', '\\'))):
            raise ValueError('Invalid pinned GCS compiler destination')
        object_name = Path(item['objectName'])
        if (object_name.is_absolute() or object_name.as_posix() != item['objectName']
                or '..' in object_name.parts):
            raise ValueError('Invalid pinned GCS compiler object name')
        destinations.add(item['destination'])
        roles.add(item.get('role'))
        identity = (item['bucket'], item['objectName'], item['generation'], item['destination'])
        if identity in identities:
            raise ValueError('Duplicate selected GCS compiler object')
        identities.add(identity)
    if not {'clang', 'clang-runtime', 'rust'} <= roles:
        raise ValueError('GCS compiler receipt lacks Clang, runtime or Rust coverage')
    return destinations


def validate_gcs_receipt(receipt, admission, profile, job, *, verified=None):
    if verified is None:
        verified = source_identity(job)
    validate_receipt_binding(receipt, admission, verified, job)
    if profile not in ('apk', 'internal', 'aab') or receipt.get('profile') != profile:
        raise ValueError('GCS compiler receipt differs from the admitted build')
    destinations = selected_gcs_destinations(admission)
    # JSON equality also distinguishes booleans from integer archive identities.
    selected_gcs_destinations({'gcsObjects': receipt.get('objects')})
    if receipt_digest(receipt['objects']) != receipt_digest(admission['gcsObjects']):
        raise ValueError('GCS compiler receipt lacks the complete selected archive set')
    payloads = receipt.get('payloads')
    if not isinstance(payloads, dict) or set(payloads) != destinations:
        raise ValueError('GCS compiler receipt lacks a complete private payload manifest')
    for destination, expected in payloads.items():
        if not is_digest(expected) or payload_digest(job, [destination]) != expected:
            raise ValueError(f'Private GCS compiler payload differs from its authenticated archive: {destination}')
    content = {name: value for name, value in receipt.items() if name != 'verifiedGcsSha256'}
    digest = receipt_digest(content)
    if receipt.get('verifiedGcsSha256') != digest:
        raise ValueError('GCS compiler receipt digest is incomplete or inconsistent')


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


def verify_private_inputs(job, site, verified, profile):
    if not isinstance(verified, dict) or profile not in ('apk', 'internal', 'aab'):
        raise ValueError('Invalid private Android source verification or profile')
    for name in ('chromiumBase', 'sourceHead', 'chromiumTree', 'v8Tree'):
        if not is_digest(verified.get(name), 40):
            raise ValueError(f'Private Android build is missing its verified {name}')
    actual = source_identity(job)
    if any(verified[name] != value for name, value in actual.items()):
        raise ValueError('Private Android source differs from its verified input identity')
    # #444 supplies recursive DEPS/GCS validation. A private copy alone cannot
    # authenticate ignored dependency inputs, so prerequisite-only builds stop.
    driver = preflight_private_build()
    browser = Path(__file__).resolve().parents[2]
    product_commit = current_product_commit(driver)
    origin = read_private_context(job)
    admission = origin.get('syncAdmission')
    validate_sync_admission(site, admission, product_commit)
    if verified['chromiumBase'] != admission['chromiumBase']:
        raise ValueError('Private source verification names another admitted Chromium base')
    validate_snapshot_origin(job, site, origin, admission)
    dependency_receipt = driver['verify_android_private_deps'](
        job, admission=admission, browser=browser, product_commit=product_commit)
    validate_receipt_binding(dependency_receipt, admission, verified, job)
    dependency_digest = dependency_receipt.get('gitDependenciesSha256')
    if not is_digest(dependency_digest):
        raise ValueError('Private Android builds require a complete dependency digest')
    pins = read_package_pins(verified['chromiumBase'])
    required = required_packages(pins, profile)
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
        inventory = verify_installation(site / 'src', site, profile, verified['chromiumBase'],
                                        donor_head, pins, required,
                                        Path(reference) if reference else None, shutil.which('git'), client,
                                        tools, reserve=reserve)
        validate_cipd_receipt(inventory, required, admission, profile)
        for name in required:
            target = private_member(job, Path(name), reserve=reserve)
            if target.resolve() != target:
                raise ValueError(f'Private tool destination must be a physical directory: {target}')
            if target.is_dir():
                shutil.rmtree(target)
            elif os.path.lexists(target):
                target.unlink()
            staging_space(target.parent, reserve, entries=1)
            (tools / name).rename(target)
    require_free_space(job, reserve)
    gcs_reference = os.environ.get('AEGIS_ANDROID_GCS_ARCHIVES')
    gcs = driver['verify_android_private_gcs'](job, admission=admission, browser=browser,
                                              product_commit=product_commit, profile=profile,
                                              archives=Path(gcs_reference) if gcs_reference else None)
    validate_gcs_receipt(gcs, admission, profile, job, verified=verified)
    return {**verified, **{name: admission[name] for name in ADMISSION_BINDINGS},
            'schemaVersion': 1, 'receiptKind': 'build-inputs', 'profile': profile,
            'privateSourceDevice': (job / 'src').stat().st_dev,
            'privateSourceInode': (job / 'src').stat().st_ino,
            'verifiedCipdSha256': inventory['verifiedCipdSha256'],
            'gitDependenciesSha256': dependency_digest, 'verifiedGcsSha256': gcs['verifiedGcsSha256'],
            'productCommit': product_commit, 'siteId': admission['siteId'],
            'syncConfigSha256': admission['syncConfigSha256'], 'gcsReceipt': gcs, 'cipdReceipt': inventory,
            'privateCipdPayloadSha256': payload_digest(job, required)}


def revalidate_private_inputs(job, inputs, *, descriptor=8, retained=False):
    origin = read_private_context(job)
    site = Path(origin['site'])
    if retained:
        site_lock_mode(site, descriptor)
        site_coordination(site, required=True, protected=True)
    else:
        check_snapshot_lease(job, job / 'src', descriptor)
    admission = origin['syncAdmission']
    driver = preflight_private_build()
    product_commit = current_product_commit(driver)
    validate_sync_admission(site, admission, product_commit, retained=retained)
    validate_snapshot_origin(job, site, origin, admission)
    validate_input_seal(job, origin, inputs)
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
    required = required_packages(read_package_pins(inputs['chromiumBase']), inputs['profile'])
    validate_cipd_receipt(inputs.get('cipdReceipt'), required, admission, inputs['profile'])
    if inputs['cipdReceipt']['verifiedCipdSha256'] != inputs['verifiedCipdSha256']:
        raise ValueError('Private CIPD receipt differs from the input seal')
    if payload_digest(job, required) != inputs['privateCipdPayloadSha256']:
        raise ValueError('Private CIPD payload changed during compilation')
    validate_gcs_receipt(inputs.get('gcsReceipt'), admission, inputs['profile'], job, verified=inputs)
    if inputs['gcsReceipt']['verifiedGcsSha256'] != inputs['verifiedGcsSha256']:
        raise ValueError('Private GCS receipt differs from the input seal')
    check_site_lock(site, descriptor)


def verify_snapshot_source(job, *, descriptor=8, retained=False):
    """Supply a fresh context to #444, whose shell protocol holds its lease on 8."""
    browser = Path(__file__).resolve().parents[2]
    context = read_private_context(job)
    check_site_lock(Path(context['site']), descriptor)
    sys.path.insert(0, str(browser / 'scripts'))
    verifier = runpy.run_path(str(browser / 'scripts/verify-build-source.py'))
    if retained:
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
    for executable in ('git', 'bash'):
        trusted_program(shutil.which(executable))
    trusted_build_directory(Path(os.environ.get('DEPOT_TOOLS_DIR', Path.home() / 'depot_tools')))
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
    driver = preflight_private_build()
    require_unused_output(site, output, parent)
    admission = admit_registered_sync(site, 8, driver)
    if profile == 'aab' and admission['productCommit'] != product_sha:
        raise ValueError('Delivery lifecycle marker differs from the admitted product commit')
    job = create_snapshot(site, parent, minimum_free_gib=int(os.environ.get('AEGIS_ANDROID_MIN_FREE_GB', '80')),
                          admission=admission)
    private_out = job / 'src/out' / relative
    sys.path.insert(0, str(browser / 'scripts'))
    verifier = runpy.run_path(str(browser / 'scripts/verify-build-source.py'))
    context = read_private_context(job)
    source_verification = verifier['verify_source'](job / 'src', browser=browser, platform='android', private_context=context)
    verified = verify_private_inputs(job, site, source_verification, profile)
    context = seal_private_inputs(job, verified)
    environment = dict(os.environ, CHROMIUM_ROOT=str(job), OUT_DIR=str(private_out),
                       AEGIS_ANDROID_PRIVATE_JOB=str(job),
                       CHROMIUM_BUILDTOOLS_PATH=str(job / 'src/buildtools'))
    subprocess.run(command, env=environment, check=True, pass_fds=(8,))
    require_exclusive_build_lease(site, 8)
    final = verifier['verify_source'](job / 'src', browser=browser, platform='android', private_context=context)
    if final != source_verification:
        raise ValueError('Private source identity changed during compilation')
    revalidate_private_inputs(job, verified)
    record_snapshot(site, output, job, verified)
    return private_out


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--site', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--parent', type=Path, required=True)
    parser.add_argument('--resolve', choices=('source', 'output', 'identity'))
    parser.add_argument('command', nargs=argparse.REMAINDER)
    args = parser.parse_args()
    try:
        command = args.command[1:] if args.command[:1] == ['--'] else args.command
        if args.resolve:
            site = args.site.resolve(strict=True)
            if args.resolve == 'identity':
                print(json.dumps(resolve_private_identity(site, args.output, args.parent)))
            else:
                check_site_lock(site, 8)
                record = retained_snapshot(site, args.output, args.parent)
                print(Path(record['job']) / 'src' if args.resolve == 'source' else record['privateOutput'])
        else:
            print(run_build(args.site.resolve(strict=True), args.output, args.parent, command))
    except Exception as error:
        print(f'Private Android build failed: {error}', file=sys.stderr)
        sys.exit(1)
