"""Copy Android build inputs into storage owned exclusively by the build account."""
from pathlib import Path
import ast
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

from android_cipd import private_job_directory, require_external_snapshot, source_query
from android_cipd import check_site_lock, trusted_build_directory
from android_cipd import read_package_pins, required_packages, verify_installation


def git_environment():
    environment = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
    environment.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull,
                       GIT_NO_LAZY_FETCH='1', GIT_TERMINAL_PROMPT='0')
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


def copy_regular(source, destination):
    """Read through a descriptor, without following an installed file link."""
    descriptor = os.open(source, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(descriptor, 'rb') as incoming:
        metadata = os.fstat(incoming.fileno())
        if not stat.S_ISREG(metadata.st_mode):
            raise ValueError(f'Expected a regular snapshot input: {source}')
        with destination.open('xb') as output:
            shutil.copyfileobj(incoming, output)
            os.fchmod(output.fileno(), 0o700 if metadata.st_mode & 0o111 else 0o600)


def import_git(source, destination):
    # Query object identity with the read-only Git driver. Never import donor
    # configuration, hooks, index flags, replace refs or executable filters.
    query = source_query(source, 'git')
    if any(not row.startswith('H ') for row in query('-c', 'core.quotePath=true', 'ls-files', '-v').splitlines()):
        raise ValueError(f'Android source index hides tracked files: {source}')
    head = query('rev-parse', '--verify', 'HEAD^{commit}')
    shallow = Path(query('rev-parse', '--path-format=absolute', '--git-path', 'shallow'))
    storage = Path(query('rev-parse', '--path-format=absolute', '--git-path', 'objects'))
    snapshot_git(destination, 'init', '-q', '--template=',
                 '--object-format=' + ('sha1' if len(head) == 40 else 'sha256'))
    objects = destination / '.git/objects'
    pending = [storage]
    for row in query('-c', 'core.quotePath=true', 'count-objects', '-v').splitlines():
        if row.startswith('alternate: '):
            value = row.removeprefix('alternate: ')
            pending.append(Path(os.fsdecode(ast.literal_eval('b' + value))
                                if value.startswith('"') else value))
    copied = set()
    while pending:
        store = pending.pop().resolve(strict=True)
        if store in copied:
            continue
        copied.add(store)
        for folder in store.iterdir():
            if folder.name == 'pack' or (len(folder.name) == 2 and all(c in '0123456789abcdef' for c in folder.name)):
                target = objects / folder.name
                target.mkdir(exist_ok=True, mode=0o700)
                for member in folder.iterdir():
                    # Object databases are data. No file in the new database
                    # may retain an alternate or link to the maintenance tree.
                    if folder.name == 'pack' and member.suffix not in ('.pack', '.idx', '.rev'):
                        continue
                    output = target / member.name
                    if not output.exists():
                        copy_regular(member.resolve(strict=True), output)
    if shallow.is_file():
        copy_regular(shallow, destination / '.git/shallow')
    (destination / '.git/HEAD').write_text(head + '\n', encoding='ascii')
    snapshot_git(destination, 'read-tree', head)
    snapshot_git(destination, 'fsck', '--strict', '--no-reflogs', '--no-dangling', head)
    return head


def copy_source(source, destination):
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
                copy_regular(member, output)
            elif stat.S_ISLNK(metadata.st_mode):
                value = os.readlink(member)
                resolved = (member.parent / value).resolve(strict=False)
                if Path(value).is_absolute() or not resolved.is_relative_to(source):
                    raise ValueError(f'Snapshot input link escapes the source: {member}')
                output.symlink_to(value)
            else:
                raise ValueError(f'Unsupported snapshot input: {member}')
    for donor, private in repositories:
        import_git(donor, private)


def create_snapshot(site, parent):
    """Return a retained private copy. Callers must verify it before compiling."""
    site = Path(site).resolve(strict=True)
    parent = private_job_directory(Path(parent))
    source = site / 'src'
    if source.is_symlink() or not source.is_dir():
        raise ValueError('Private builds require the physical registered source directory')
    require_external_snapshot(parent, site, source)
    if os.name != 'posix' or os.geteuid() == 0 or source.stat().st_uid == os.geteuid():
        raise ValueError('Private builds require distinct maintenance and unprivileged build accounts')
    job = Path(tempfile.mkdtemp(prefix='android-build-', dir=parent))
    # Keep failed copies for diagnosis. A job becomes usable only after the
    # caller verifies its complete source and tool receipts.
    copy_source(source, job / 'src')
    copy_regular(site / '.gclient', job / '.gclient')
    state = {'site': str(site), 'sourceDevice': source.stat().st_dev,
             'sourceInode': source.stat().st_ino}
    (job / 'origin.json').write_text(json.dumps(state), encoding='utf-8')
    return job


def registry_path(site, output, parent):
    key = hashlib.sha256(os.fsencode(str(site)) + b'\0' + os.fsencode(str(output))).hexdigest()
    return private_job_directory(Path(parent)) / (key + '.json')


def record_snapshot(site, output, job, verified):
    """Seal private location and verified identities for later packaging."""
    job = private_job_directory(Path(job))
    output = Path(output)
    relative = output.relative_to(Path(site) / 'src/out')
    private_out = job / 'src/out' / relative
    if private_out.resolve() != private_out:
        raise ValueError('Snapshot output must be a physical private directory')
    value = {'site': str(site), 'output': str(output), 'job': str(job),
             'privateOutput': str(private_out), 'verified': verified}
    path = registry_path(site, output, job.parent)
    temporary = path.with_suffix('.next-' + job.name)
    with temporary.open('x', encoding='utf-8') as stream:
        os.fchmod(stream.fileno(), 0o600)
        json.dump(value, stream)
    os.replace(temporary, path)
    return value


def retained_snapshot(site, output, parent):
    """Resolve a build-owned record without trusting public sidecar files."""
    path = registry_path(site, output, parent)
    with path.open('r', encoding='utf-8') as stream:
        metadata = os.fstat(stream.fileno())
        if path.is_symlink() or metadata.st_uid != os.geteuid() or metadata.st_mode & 0o077:
            raise ValueError('Snapshot record must belong exclusively to the build account')
        record = json.load(stream)
    if record['site'] != str(site) or record['output'] != str(output):
        raise ValueError('Snapshot record belongs to another output')
    job = private_job_directory(Path(record['job']))
    if job.parent != Path(parent).resolve(strict=True):
        raise ValueError('Snapshot job escaped private build storage')
    relative = Path(output).relative_to(Path(site) / 'src/out')
    private_out = job / 'src/out' / relative
    if private_out.resolve() != private_out or record['privateOutput'] != str(private_out):
        raise ValueError('Snapshot record has an invalid private output')
    return record


def check_snapshot_lease(job, source, descriptor):
    job = private_job_directory(Path(job))
    if job / 'src' != Path(source):
        raise ValueError('Private build source differs from the admitted snapshot')
    origin = json.loads((job / 'origin.json').read_bytes())
    site = Path(origin['site'])
    check_site_lock(site, descriptor)
    details = (site / 'src').stat()
    if (details.st_dev, details.st_ino) != (origin['sourceDevice'], origin['sourceInode']):
        raise ValueError('Registered source was replaced during private compilation')
    return site


def verify_private_inputs(job, site, verified, profile):
    for name in ('chromiumBase', 'sourceHead', 'chromiumTree', 'v8Tree'):
        if not re.fullmatch('[0-9a-f]{40}', verified.get(name, '')):
            raise ValueError(f'Private Android build is missing its verified {name}')
    actual = {'sourceHead': snapshot_git(job / 'src', 'rev-parse', 'HEAD').decode().strip(),
              'chromiumTree': snapshot_git(job / 'src', 'rev-parse', 'HEAD^{tree}').decode().strip(),
              'v8Tree': snapshot_git(job / 'src/v8', 'rev-parse', 'HEAD^{tree}').decode().strip()}
    if any(verified[name] != value for name, value in actual.items()):
        raise ValueError('Private Android source differs from its verified input identity')
    # #444 supplies recursive DEPS/GCS validation. A private copy alone cannot
    # authenticate ignored dependency inputs, so prerequisite-only builds stop.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    driver_path = trusted_program(Path(__file__).with_name('candidate.py'))
    driver = runpy.run_path(driver_path)
    dependency_validator = driver.get('android_dependency_digest')
    if dependency_validator is None:
        raise ValueError('Formal Android builds require the recursive dependency verifier delivered with #444')
    browser = Path(__file__).resolve().parents[2]
    product_commit = driver['git'](browser, 'rev-parse', 'HEAD')
    dependency_digest = dependency_validator(job / 'src', browser, product_commit)
    if not re.fullmatch('[0-9a-f]{64}', dependency_digest or ''):
        raise ValueError('Private Android builds require a complete dependency digest')
    pins = read_package_pins(verified['chromiumBase'])
    required = required_packages(pins, profile)
    client = os.environ.get('CUSTOM_CIPD_CLIENT') or shutil.which('cipd')
    if not client:
        raise ValueError('Private Android builds require the provisioned CIPD verifier')
    client = trusted_program(client)
    tools = job / 'tools'
    tools.mkdir(mode=0o700)
    reference = os.environ.get('AEGIS_ANDROID_CIPD_ARCHIVES')
    inventory = verify_installation(site / 'src', site, profile, verified['chromiumBase'],
                                    verified['sourceHead'], pins, required,
                                    Path(reference) if reference else None, shutil.which('git'), client, tools)
    if not re.fullmatch('[0-9a-f]{64}', inventory.get('verifiedCipdSha256') or ''):
        raise ValueError('Private Android builds require a complete verified tool digest')
    for name in required:
        target = job / name
        if target.resolve() != target:
            raise ValueError(f'Private tool destination must be a physical directory: {target}')
        if target.is_dir() and not target.is_symlink():
            shutil.rmtree(target)
        elif os.path.lexists(target):
            target.unlink()
        shutil.copytree(tools / name, target, symlinks=True)
    return {**verified, 'receiptKind': 'build-inputs', 'profile': profile,
            'verifiedCipdSha256': inventory['verifiedCipdSha256'],
            'gitDependenciesSha256': dependency_digest}


def run_build(site, output, parent, command):
    if not command:
        raise ValueError('Missing private build command')
    browser = Path(__file__).resolve().parents[2]
    trusted_build_directory(browser)
    for executable in ('git', 'bash'):
        trusted_program(shutil.which(executable))
    trusted_build_directory(Path(os.environ.get('DEPOT_TOOLS_DIR', Path.home() / 'depot_tools')))
    check_site_lock(site, 8)
    relative = output.relative_to(site / 'src/out')
    if len(relative.parts) != 1 or output.resolve() != output:
        raise ValueError('Private builds require a physical output directly below src/out')
    if output.name.startswith('AegisAndroidDelivery-') and os.path.lexists(output):
        marker = output / '.aegis-build-owner'
        expected = f"{os.environ.get('GITHUB_RUN_ID', '')}\n{os.environ.get('GITHUB_SHA', '')}\n"
        if (os.environ.get('AEGIS_ANDROID_DELIVERY_MARKER') != '1' or output.is_symlink()
                or not output.is_dir() or set(output.iterdir()) != {marker}
                or marker.is_symlink() or not marker.is_file() or marker.read_text() != expected):
            raise ValueError('Delivery requires an empty registered output with only its admitted lifecycle marker')
    job = create_snapshot(site, parent)
    private_out = job / 'src/out' / relative
    sys.path.insert(0, str(browser / 'scripts'))
    verifier = runpy.run_path(str(browser / 'scripts/verify-build-source.py'))
    verified = verifier['verify_source'](job / 'src', browser=browser, platform='android')
    profile = 'aab' if '--app-bundle' in command else 'internal' if '--internal-access-options' in command else 'apk'
    verified = verify_private_inputs(job, site, verified, profile)
    environment = dict(os.environ, CHROMIUM_ROOT=str(job), OUT_DIR=str(private_out),
                       AEGIS_ANDROID_PRIVATE_JOB=str(job))
    subprocess.run(command, env=environment, check=True, pass_fds=(8,))
    final = verifier['verify_source'](job / 'src', browser=browser, platform='android')
    if any(final.get(key) != value for key, value in verified.items()
           if key not in ('receiptKind', 'profile', 'verifiedCipdSha256', 'gitDependenciesSha256')):
        raise ValueError('Private source identity changed during compilation')
    record_snapshot(site, output, job, verified)
    return private_out


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--site', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--parent', type=Path, required=True)
    parser.add_argument('--resolve', choices=('source', 'output'))
    parser.add_argument('command', nargs=argparse.REMAINDER)
    args = parser.parse_args()
    try:
        command = args.command[1:] if args.command[:1] == ['--'] else args.command
        if args.resolve:
            record = retained_snapshot(args.site.resolve(strict=True), args.output, args.parent)
            print(Path(record['job']) / 'src' if args.resolve == 'source' else record['privateOutput'])
        else:
            print(run_build(args.site.resolve(strict=True), args.output, args.parent, command))
    except Exception as error:
        print(f'Private Android build failed: {error}', file=sys.stderr)
        sys.exit(1)
