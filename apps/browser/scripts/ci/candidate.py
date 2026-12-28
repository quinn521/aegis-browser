#!/usr/bin/env python3
"""专用构建机的三平台候选流程；失败保留源码、产物及日志。"""
import argparse
import ast
from configparser import ConfigParser
from contextlib import ExitStack, contextmanager, nullcontext
import copy
import datetime as dt
import fnmatch
from functools import partial
import hashlib
import importlib.util
import inspect
import io
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import platform
import plistlib
import re
import runpy
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.parse
import urllib.request
import zipfile

ROOT = Path(__file__).resolve().parents[4]
BROWSER = ROOT / 'apps/browser'
ANDROID_PRIVATE_INPUTS_API = 2
_PINNED_GIT_EXECUTABLE = globals().get('_PINNED_GIT_EXECUTABLE')
PLATFORMS = {
    'mac': ('Mac', 'Darwin', {'arm64'}, 'aegis-release.gn', 'AegisRelease'),
    'windows': ('Windows', 'Windows', {'amd64', 'x86_64'}, 'aegis-windows.gn', 'AegisRelease'),
    'android': ('Android', 'Linux', {'aarch64', 'arm64', 'amd64', 'x86_64'}, 'aegis-android.gn', 'AegisAndroid'),
}
MAC_COORDINATOR = 'access_service_coordinator_unittests'
MAC_ACCESS_OUT = 'out/AegisCandidateAccessTests'
MAC_ACCESS_FILES = ('core-manifest.json', 'node.json')
REQUIRED_CHECKS = {'native_tests', 'browser_smoke', 'actor_permissions', 'v8_security_regressions'}
RELEASE_PLATFORM = {'mac': 'mac-arm64', 'windows': 'win-x64', 'android': 'android-arm64'}
# The candidate builds both the product APK and the native test APK.
ANDROID_CANDIDATE_PROFILE = 'internal'
ANDROID_CANDIDATE_OUTPUT = 'AegisAndroidCandidate'

spec = importlib.util.spec_from_file_location('release_contract', BROWSER / 'scripts/release-contract.py')
contract = importlib.util.module_from_spec(spec)
spec.loader.exec_module(contract)


def now():
    return dt.datetime.now(dt.timezone.utc).isoformat()


def replace_file(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=f'.{path.name}.')
    temporary = Path(name)
    try:
        with os.fdopen(fd, 'wb') as stream:
            if hasattr(os, 'fchmod'):
                os.fchmod(stream.fileno(), 0o644)
            stream.write(content)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def write_json(path, value):
    replace_file(path, (json.dumps(value, ensure_ascii=False, indent=2) + '\n').encode('utf-8'))


def sha256(path):
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def system_tool(name):
    found = shutil.which(name)
    if not found:
        raise ValueError(f'缺少所需工具：{name}')
    return str(Path(found).resolve(strict=True))


def git_executable():
    """从构建机可信 PATH 解析原生 Git；Windows 拒绝批处理入口及指向批处理的链接。"""
    if _PINNED_GIT_EXECUTABLE:
        return _PINNED_GIT_EXECUTABLE
    executable = system_tool('git.exe' if os.name == 'nt' else 'git')
    if os.name == 'nt' and Path(executable).suffix.lower() != '.exe':
        raise ValueError('Windows Git 必须是原生 EXE，不能经过批处理解释器')
    if os.name == 'posix':
        metadata = Path(executable).stat()
        if not stat.S_ISREG(metadata.st_mode) or (metadata.st_mode & 0o022) or metadata.st_uid not in (0, os.geteuid()):
            raise ValueError(f'Untrusted Git executable: {executable}')
    return executable


def git(src, *args, env=None, binary=False, timeout=None):
    """执行脚本选定的 Git 操作；参数保持独立字面值，不接受远端提供的命令或工具。"""
    prefix = [git_executable()]
    if '--no-replace-objects' not in args:
        prefix.append('--no-replace-objects')
    kwargs = {'env': env, 'text': not binary, 'shell': False}
    if not binary:
        kwargs['encoding'] = 'utf-8'
    if timeout is not None:
        kwargs['timeout'] = timeout
    # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit.dangerous-subprocess-use-audit, python.lang.security.audit.dangerous-subprocess-use-tainted-env-args.dangerous-subprocess-use-tainted-env-args
    output = subprocess.check_output([*prefix, '-C', str(src), *args], **kwargs)  # nosec B603
    return output if binary else output.strip()


def _git_supports_binary():
    target = getattr(git, 'side_effect', None)
    fn = target if callable(target) else git
    try:
        return 'binary' in inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False


def _git_blob(repo, spec_arg, fallback_path):
    if _git_supports_binary():
        raw = git(repo, 'show', spec_arg, binary=True)
        return raw.encode('utf-8') if isinstance(raw, str) else raw
    return fallback_path.read_bytes()


def git_records(src, *args, env, allowed_status=(0,), stdin=None):
    argv = [git_executable(), '--no-replace-objects', '-C', str(src), *args]
    if stdin is not None:
        # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit.dangerous-subprocess-use-audit
        result = subprocess.run(argv, input=stdin, stdout=subprocess.PIPE, env=env, shell=False)  # nosec B603
        if result.returncode not in allowed_status:
            raise subprocess.CalledProcessError(result.returncode, argv)
        records = result.stdout.split(b'\0')
        if records.pop():
            raise ValueError('Git output contains an unterminated record')
        yield from records
        return
    # Only literal Git commands that produce NUL-terminated records reach this helper.
    # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit.dangerous-subprocess-use-audit
    with subprocess.Popen(argv, stdout=subprocess.PIPE, env=env, shell=False) as process:  # nosec B603
        remainder = b''
        for chunk in iter(lambda: process.stdout.read(64 * 1024), b''):
            records = (remainder + chunk).split(b'\0')
            remainder = records.pop()
            yield from records
        if process.wait() not in allowed_status:
            raise subprocess.CalledProcessError(process.returncode, argv)
        if remainder:
            raise ValueError('Git output contains an unterminated record')


def product_status(root):
    # 工作流先下载当次证据；只排除此固定输出目录，不能排除构建输入。
    if git(root, 'ls-files', '--', 'ci-evidence'):
        raise ValueError('ci-evidence不得包含已跟踪的产品文件')
    return git(root, 'status', '--porcelain', '--', '.', ':(exclude)ci-evidence')


def series_names(contents):
    names = [s.strip() for s in contents.splitlines()
             if s.strip() and not s.lstrip().startswith('#')]
    if not names or len(names) != len(set(names)):
        raise ValueError('补丁列表为空或重复')
    for name in names:
        if Path(name).name != name or '..' in name or '\\' in name:
            raise ValueError('不安全的补丁路径：' + name)
    return names


def series(directory):
    names = series_names((directory / 'series').read_text())
    for name in names:
        if not (directory / name).is_file():
            raise ValueError('补丁不存在：' + name)
    return names


def verify_repository_indexes(source, *, android):
    if android:
        guard = runpy.run_path(str(BROWSER / 'scripts/ci/android_cipd.py'))
        guard['require_patch_v8'](source.parent, source / 'v8')
    for repository in (source, source / 'v8'):
        query = guard['source_query'](repository, git_executable()) if android else lambda *args: git(repository, *args)
        if Path(query('rev-parse', '--show-toplevel')).resolve() != repository:
            raise ValueError('构建依赖缺少独立 Git 来源，不能借用父仓库身份：' + str(repository))
        if android:
            entries = query('-c', 'core.quotePath=true', 'ls-files', '-v')
            for entry in entries.splitlines():
                if not entry.startswith('H '):
                    raise ValueError(f'Android source index must expose all tracked files: {repository}: {entry}')


def apply_if_base(src, base, patches, log, *, site_fd=None, supervisor=None):
    """只在干净官方基线上首次应用补丁；冲突保留 git am 现场。"""
    if git(src, 'status', '--porcelain', '--ignore-submodules=all'):
        raise ValueError('源码不干净，禁止覆盖补丁冲突现场')
    if git(src, 'rev-parse', 'HEAD') != base:
        return  # 已迁移的源码随后必须通过完整树比对。
    inherited = () if site_fd is None else (site_fd,)
    with log.open('w', encoding='utf-8') as output:
        for name in series(patches):
            output.write('正在应用：' + name + '\n')
            output.flush()
            argv = [git_executable(), '--no-replace-objects', '-C', str(src), '-c', 'user.name=Aegis CI',
                    '-c', 'user.email=aegis-ci@users.noreply.github.com', 'am', '--3way', str(patches / name)]
            if sys.platform == 'linux' and supervisor is not None:
                sup_env = ({**os.environ, 'AEGIS_CHROMIUM_SITE_LOCK_FD': str(site_fd),
                            'AEGIS_CHROMIUM_SITE_LOCK_MODE': 'exclusive'}
                           if site_fd is not None else None)
                with supervised_linux_command(argv, src, output, subprocess.STDOUT, supervisor,
                                              env=sup_env, pass_fds=inherited) as process:
                    returncode = process.wait()
            else:
                # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit.dangerous-subprocess-use-audit, python.lang.security.audit.dangerous-subprocess-use-tainted-env-args.dangerous-subprocess-use-tainted-env-args
                result = subprocess.run(argv, stdout=output, stderr=subprocess.STDOUT, shell=False, pass_fds=inherited)  # nosec B603
                returncode = result.returncode
            if returncode:
                raise RuntimeError('补丁冲突已保留：' + name)


def verify_tree(src, base, patches):
    """从已同步的官方基线离线重放补丁，要求完整源码树一致，不自动补取缺失对象。"""
    offline_env = dict(os.environ, GIT_NO_LAZY_FETCH='1')
    if git(src, 'status', '--porcelain', '--ignore-submodules=all', env=offline_env):
        raise ValueError('源码有未保存的改动或冲突，保留现场后停止：' + str(src))
    expected = replay_tree(src, base, [patches / name for name in series(patches)], offline_env)
    actual = git(src, 'rev-parse', 'HEAD^{tree}', env=offline_env)
    if expected != actual:
        raise ValueError('构建机源码与本次候选补丁不一致，禁止编译旧源码')
    return actual


def replay_tree(src, base, patch_files, offline_env, *, trust_args=()):
    replay_git = partial(git, src, *trust_args)
    original_objects = replay_git('rev-parse', '--path-format=absolute', '--git-path', 'objects', env=offline_env)
    with tempfile.TemporaryDirectory(prefix='aegis-ci-verify-') as directory:
        temporary = Path(directory)
        objects = temporary / 'objects'
        (objects / 'info').mkdir(parents=True)
        (objects / 'info/alternates').write_text(
            Path(original_objects).as_posix() + '\n', encoding='utf-8', newline='\n')
        env = dict(offline_env, GIT_INDEX_FILE=str(temporary / 'index'),
                   GIT_OBJECT_DIRECTORY=str(objects))
        replay_git('read-tree', base, env=env)
        # 按顺序分批重放，避免为每个补丁重写整个 Chromium 索引，也限制 Windows 命令行长度。
        files = [str(patch_file) for patch_file in patch_files]
        for start in range(0, len(files), 32):
            replay_git('apply', '--cached', '--whitespace=nowarn', *files[start:start + 32], env=env)
        return replay_git('write-tree', env=env)


def verify_sync_v8(source, patches, incoming_pin):
    """Authenticate both outgoing trees from committed product inputs before sync."""
    directory = patches.relative_to(ROOT).as_posix()
    if patches not in (BROWSER / 'patches', BROWSER / 'patches-android') or not re.fullmatch('[0-9a-f]{40}', incoming_pin):
        raise ValueError('Invalid Chromium sync inputs')
    v8 = source / 'v8'
    guard = runpy.run_path(str(BROWSER / 'scripts/ci/android_cipd.py'))
    guard['require_patch_v8'](source.parent, v8)
    executable = git_executable()
    queries = {}
    for repo, label, submodules in ((source, 'Chromium', 'all'), (v8, 'V8', 'none')):
        guard['require_sync_repository'](source.parent, repo)
        query = guard['source_query'](repo, executable)
        queries[repo] = query
        entries = query('-c', 'core.quotePath=true', 'ls-files', '-v').splitlines()
        if repo == source and sys.platform.startswith('linux') and 'S DEPS' in entries:
            committed = query('show', 'HEAD:DEPS', raw=True)
            legacy = committed.replace(b'infra/3pp/tools/gperf/${{platform}}', b'infra/3pp/tools/gperf/linux-amd64', 1)
            deps = repo / 'DEPS'
            deps_executable = query('ls-tree', 'HEAD', '--', 'DEPS').startswith('100755 blob ')
            if (not deps.is_symlink() and deps.is_file() and bool(deps.stat().st_mode & 0o100) == deps_executable
                    and deps.read_bytes() in (committed, legacy)):
                entries.remove('S DEPS')
        if (any(not entry.startswith('H ') for entry in entries)
                or query('status', '--porcelain', '--untracked-files=all', '--ignore-submodules=' + submodules)
                or query('diff-index', '--cached', '--name-only', '--ignore-submodules=none', 'HEAD', '--')
                or any(Path(query('rev-parse', '--path-format=absolute', '--git-path', name)).exists()
                       for name in ('rebase-apply', 'rebase-merge', 'MERGE_HEAD', 'CHERRY_PICK_HEAD'))):
            raise ValueError(f'Refusing to sync local {label} changes')

    chromium, v8_query = queries[source], queries[v8]
    if not chromium('ls-tree', 'HEAD', '--', 'v8').startswith('160000 commit '):
        raise ValueError('Refusing to sync Chromium without its V8 gitlink')
    product = guard['source_query'](ROOT, executable)
    browser_path = BROWSER.relative_to(ROOT).as_posix()
    global_pin = browser_path + '/CHROMIUM_COMMIT'
    android_pin = browser_path + '/ci-pins/android.json'
    paths = (directory, global_pin, android_pin) if patches.name == 'patches-android' else (directory, global_pin)
    head = product('rev-parse', '--verify', 'HEAD^{commit}')
    # Follow both sides of a backflow even when a merge carries one parent's
    # inputs unchanged. Path filtering keeps commits that introduce new inputs.
    revisions = product('log', '--full-history', '--topo-order', '--format=%H', head, '--', *paths).splitlines()
    offline_env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
    replay_trust = {repo: guard['scoped_git_trust'](repo, executable, offline_env) for repo in queries}
    offline_env.update(GIT_NO_LAZY_FETCH='1', GIT_ALLOW_PROTOCOL='', GIT_NO_REPLACE_OBJECTS='1',
                       GIT_GRAFT_FILE=os.devnull, GIT_OPTIONAL_LOCKS='0', GIT_CONFIG_GLOBAL=os.devnull,
                       GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_COUNT='2',
                       GIT_CONFIG_KEY_0='advice.graftFileDeprecated', GIT_CONFIG_VALUE_0='false',
                       GIT_CONFIG_KEY_1='core.fsmonitor', GIT_CONFIG_VALUE_1='false')
    seen = set()

    # Try the current inputs even if the path-limited history omits HEAD.
    for revision in dict.fromkeys((head, *revisions)):
        if patches.name == 'patches-android' and product('ls-tree', revision, '--', android_pin):
            pin = json.loads(product('cat-file', 'blob', f'{revision}:{android_pin}'))
            if pin.get('patchDirectory') != patches.name:
                continue
            base = pin['commit']
        elif product('ls-tree', revision, '--', global_pin):
            base = product('cat-file', 'blob', f'{revision}:{global_pin}')
        else:
            continue
        tree = product('ls-tree', revision, '--', directory).partition('\t')[0].split()
        if not re.fullmatch('[0-9a-f]{40}', base) or tree[:2] != ['040000', 'tree'] or (base, tree[2]) in seen:
            continue
        seen.add((base, tree[2]))
        if not chromium('rev-parse', '--disambiguate=' + base):
            continue
        try:
            v8_link = chromium('ls-tree', base, '--', 'v8').partition('\t')[0].split()
            if v8_link[:2] != ['160000', 'commit']:
                continue
            with tempfile.TemporaryDirectory(prefix='aegis-sync-patches-') as temporary:
                for repo, query, start, folder in ((v8, v8_query, v8_link[2], 'v8/'), (source, chromium, base, '')):
                    names = series_names(product('cat-file', 'blob', f'{tree[2]}:{folder}series'))
                    lineage = query('rev-list', '--first-parent', '--parents', '-n', str(len(names)), 'HEAD').splitlines()
                    if (len(lineage) != len(names) or any(len(commit.split()) != 2 for commit in lineage)
                            or lineage[-1].split()[1] != start):
                        break
                    scratch = Path(temporary) / repo.name
                    scratch.mkdir()
                    for name in names:
                        (scratch / name).write_bytes(product('cat-file', 'blob', f'{tree[2]}:{folder}{name}', raw=True))
                    expected = replay_tree(repo, start, [scratch / name for name in names], offline_env,
                                           trust_args=replay_trust[repo])
                    if query('rev-parse', 'HEAD^{tree}') != expected:
                        break
                else:
                    return
        except subprocess.CalledProcessError:
            continue
    raise ValueError('Refusing to sync Chromium/V8 without an authenticated outgoing patch series')


READ_ONLY_GCLIENT_VALUE = object()


def local_gclient_value(node, constants=None):
    """Read literal configuration values and concatenations without executing .gclient."""
    if isinstance(node, ast.Name) and constants is not None and node.id in constants:
        value = constants[node.id]
        if value is READ_ONLY_GCLIENT_VALUE:
            raise ValueError(f'Gclient selection requires a literal value: {node.id}')
        return value
    if isinstance(node, ast.Dict):
        values = {}
        for key, value in zip(node.keys, node.values):
            key = local_gclient_value(key, constants)
            if key in values:
                raise ValueError(f'Duplicate gclient configuration key: {key}')
            values[key] = local_gclient_value(value, constants)
        return values
    if isinstance(node, ast.List):
        return [local_gclient_value(item, constants) for item in node.elts]
    if isinstance(node, ast.Tuple):
        return tuple(local_gclient_value(item, constants) for item in node.elts)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return local_gclient_value(node.left, constants) + local_gclient_value(node.right, constants)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod):
        return local_gclient_value(node.left, constants) % local_gclient_value(node.right, constants)
    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
            and len(node.args) == 1 and not node.keywords and node.func.id in {'Str', 'Var'}):
        value = local_gclient_value(node.args[0], constants)
        if isinstance(value, str):
            return value if node.func.id == 'Str' else '{' + value + '}'
    return ast.literal_eval(node)


def android_sync_root(src):
    if os.environ.get('CHROMIUM_ROOT'):
        return Path(os.environ['CHROMIUM_ROOT']).resolve(strict=True)
    return src.parent


def android_sync_configuration_sha256(src, architecture, configuration=None):
    profile, exclusions = android_gclient_profile(src, architecture, verify_sync=True, validate_tools=False,
                                                 configuration=configuration)
    inputs = {'profile': profile, 'excludedDeps': sorted(exclusions)}
    return hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()


def android_sync_record(src, architecture, chromium_pin):
    if not re.fullmatch(r"[0-9a-f]{40}", chromium_pin):
        raise ValueError("Invalid Android sync Chromium pin")
    checkout = src.stat()
    config_sha = android_sync_configuration_sha256(src, architecture)
    return f'v3 {architecture} {chromium_pin} {checkout.st_dev}:{checkout.st_ino} {config_sha}'


def android_sync_architecture(src, chromium_pin):
    src = src.resolve(strict=True)
    site_marker = android_sync_root(src) / '.aegis-android-sync-architecture'
    git_marker = src / '.git/aegis-android-sync-architecture'
    marker = site_marker if os.path.lexists(site_marker) else (
        git_marker if os.path.lexists(git_marker) else site_marker
    )
    recovery = (
        'Run bash apps/browser/scripts/fetch-chromium.sh '
        '(formerly fetch-chromium.sh --android-sync once) to record this checkout and its dependency selection.'
    )
    if marker.is_symlink():
        raise ValueError(f'Android sync architecture marker must be a regular file: {marker}')
    if not marker.exists():
        raise ValueError(f'Android sync architecture is unrecorded: {marker}. {recovery}')
    if not marker.is_file():
        raise ValueError(f'Android sync architecture marker must be a regular file: {marker}')
    value = marker.read_text(encoding='ascii').strip()
    if not value.startswith('v3 '):
        raise ValueError(f'Android builds require an x64 gclient sync record with checkout and profile binding. {recovery}')
    android_gclient_profile(src, 'x64', verify_sync=True, sync_source=(chromium_pin, None))
    if value != android_sync_record(src, 'x64', chromium_pin):
        raise ValueError(f'Android sync record is incomplete or belongs to a different checkout, Chromium pin or dependency selection. {recovery}')
    return 'x64'


ANDROID_OPTIONAL_DEPS = (
    'src/third_party/wayland-protocols/gtk',
    'src/third_party/wayland-protocols/kde',
    'src/third_party/gperf/cipd:infra/3pp/tools/gperf/linux-arm64',
    'src/android_webview/tools/cts_archive/cipd:chromium/android_webview/tools/cts_archive',
    'src/android_webview/tools/orderfiles/arm64:chromium/android_webview/tools/orderfiles/arm64_webview_pgo',
    'src/chrome/android/orderfiles/arm64:chromium/chrome/android/orderfiles/arm64',
)


GCLIENT_SELECTION_FIELDS = frozenset({'name', 'custom_vars'})
GCLIENT_PROFILE_FIELDS = GCLIENT_SELECTION_FIELDS | {'custom_deps', 'deps_file', 'custom_hooks', 'url', 'protocol_override'}
GCLIENT_IGNORED_FIELDS = frozenset({'managed', 'safesync_url'})


def gclient_solution_value(field, value, constants, selection_only):
    if field == 'url':
        try:
            return local_gclient_value(value, constants)
        except (TypeError, ValueError):
            return None
    if not (selection_only and field == 'custom_vars' and isinstance(value, ast.Dict)):
        return local_gclient_value(value, constants)
    values = {}
    for setting, expression in zip(value.keys, value.values):
        if local_gclient_value(setting, constants) == 'checkout_android':
            if 'checkout_android' in values:
                raise ValueError('Duplicate checkout_android gclient override')
            values['checkout_android'] = local_gclient_value(expression, constants)
    return values


def gclient_solutions(node, constants, selection_only):
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return gclient_solutions(node.left, constants, selection_only) + gclient_solutions(node.right, constants, selection_only)
    if not isinstance(node, (ast.List, ast.Tuple)):
        raise ValueError('Unsupported gclient solutions declaration')
    selected = []
    for item in node.elts:
        if not isinstance(item, ast.Dict):
            raise ValueError('Unsupported gclient solution')
        fields = {ast.literal_eval(key): value for key, value in zip(item.keys, item.values)}
        if len(fields) != len(item.keys):
            raise ValueError('Duplicate gclient solution key')
        needed = GCLIENT_SELECTION_FIELDS if selection_only else GCLIENT_PROFILE_FIELDS
        selected.append({key: gclient_solution_value(key, fields[key], constants, selection_only)
                         for key in fields.keys() & needed})
    return selected


def literal_environment_lookup(node):
    return (isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Load)
            and isinstance(node.value, ast.Attribute) and node.value.attr == 'environ'
            and isinstance(node.value.value, ast.Name) and node.value.value.id == 'os'
            and isinstance(node.slice, ast.Constant) and isinstance(node.slice.value, str))


def read_only_gclient_setting_call(node, constants=None):
    """Recognize common OS lookups without evaluating the local configuration."""
    parts = []
    function = node.func
    while isinstance(function, ast.Attribute):
        parts.append(function.attr)
        function = function.value
    if not isinstance(function, ast.Name) or function.id != 'os' or node.keywords:
        return False
    sizes = {
        ('exists', 'path'): {1}, ('isdir', 'path'): {1},
        ('isfile', 'path'): {1}, ('islink', 'path'): {1},
        ('get', 'environ'): {1, 2}, ('getenv',): {1, 2},
        ('abspath', 'path'): {1}, ('expanduser', 'path'): {1}, ('expandvars', 'path'): {1},
    }
    if tuple(parts) == ('join', 'path'):
        if not node.args:
            return False
    elif len(node.args) not in sizes.get(tuple(parts), ()):
        return False
    for arg in node.args:
        if literal_environment_lookup(arg) or (isinstance(arg, ast.Constant) and isinstance(arg.value, str)):
            continue
        if isinstance(arg, ast.Name) and constants is not None:
            value = constants.get(arg.id)
            if isinstance(value, str) or value is READ_ONLY_GCLIENT_VALUE:
                continue
        if isinstance(arg, ast.Call) and read_only_gclient_setting_call(arg, constants):
            continue
        return False
    return True


def desktop_nonselection_update(statement):
    if not isinstance(statement, ast.Expr) or not isinstance(statement.value, ast.Call):
        return False
    call = statement.value
    if (not isinstance(call.func, ast.Attribute) or call.func.attr != 'update'
            or len(call.args) != 1 or call.keywords):
        return False
    path = gclient_solution_override_path(call.func.value)
    if not path or path[1] not in ('custom_deps', 'custom_vars') or path[2] is not None:
        return False
    try:
        values = ast.literal_eval(call.args[0])
        return isinstance(values, dict) and (path[1] == 'custom_deps' or 'checkout_android' not in values)
    except (TypeError, ValueError):
        return False


def unrelated_gclient_conditional(statement, fields, selection_only, constants):
    """Admit conditionals limited to settings outside checkout selection."""
    allowed = (ast.If, ast.Assign, ast.Name, ast.Load, ast.Store, ast.Constant,
               ast.Dict, ast.List, ast.Tuple, ast.Set, ast.BoolOp, ast.And, ast.Or, ast.UnaryOp, ast.Not,
               ast.Compare, ast.cmpop)
    pending = [statement]
    while pending:
        node = pending.pop()
        if selection_only and desktop_nonselection_update(node):
            continue
        if selection_only and isinstance(node, ast.Assign):
            override = gclient_solution_override_path(node.targets[0]) if len(node.targets) == 1 else None
            if override:
                _, field, name = override
                if field == 'name' or (field == 'custom_vars' and name in (None, 'checkout_android')):
                    return False
                pending.append(node.value)
                continue
        if literal_environment_lookup(node):
            continue
        if isinstance(node, ast.Call):
            if not read_only_gclient_setting_call(node, constants):
                return False
            continue
        if not isinstance(node, allowed) or (isinstance(node, ast.Name) and node.id in fields):
            return False
        pending.extend(ast.iter_child_nodes(node))
    return True


def gclient_solution_override_path(target):
    keys = []
    while isinstance(target, ast.Subscript) and isinstance(target.slice, ast.Constant):
        keys.append(target.slice.value)
        target = target.value
    if not isinstance(target, ast.Name) or target.id != 'solutions' or len(keys) not in (2, 3):
        return None
    field, index = keys[-2:]
    if type(index) is not int or field not in GCLIENT_PROFILE_FIELDS | GCLIENT_IGNORED_FIELDS:
        return None
    name = None
    if len(keys) == 3:
        name = keys[0]
        if not isinstance(name, str) or field not in ('custom_vars', 'custom_deps'):
            return None
    return index, field, name


def apply_gclient_solution_override(configuration, statement, constants, selection_only):
    override = gclient_solution_override_path(statement.targets[0]) if len(statement.targets) == 1 else None
    if override is None:
        return False
    index, field, name = override
    solutions = configuration.get('solutions', [])
    if not -len(solutions) <= index < len(solutions):
        return False
    if name is None:
        needed = GCLIENT_SELECTION_FIELDS if selection_only else GCLIENT_PROFILE_FIELDS
        if field in needed:
            solutions[index][field] = gclient_solution_value(field, statement.value, constants, selection_only)
        return True
    if selection_only and (field != 'custom_vars' or name != 'checkout_android'):
        return True
    overrides = solutions[index].get(field)
    if not isinstance(overrides, dict):
        return False
    overrides[name] = local_gclient_value(statement.value, constants)
    return True


def gclient_platform_literals(statements, selected_fields):
    """Find literal platform sequences used only as inputs to platform selection."""
    literals = {}
    other_uses = set()
    for statement in statements:
        if isinstance(statement, ast.Assign) and len(statement.targets) == 1 and isinstance(statement.targets[0], ast.Name):
            name = statement.targets[0].id
            value = statement.value
            if isinstance(value, (ast.List, ast.Tuple)) and all(
                    isinstance(item, ast.Constant) and isinstance(item.value, str) for item in value.elts):
                literals[statement] = name
                continue
            if name in selected_fields and name in ('target_os', 'target_cpu'):
                allowed = (ast.Name, ast.Load, ast.BinOp, ast.Add, ast.List, ast.Tuple, ast.Constant)
                if all(isinstance(node, allowed) for node in ast.walk(value)):
                    continue
        if (isinstance(statement, ast.AugAssign) and isinstance(statement.op, ast.Add)
                and isinstance(statement.target, ast.Name) and statement.target.id in selected_fields
                and statement.target.id in ('target_os', 'target_cpu')
                and all(isinstance(node, (ast.Name, ast.Load, ast.BinOp, ast.Add, ast.List, ast.Tuple, ast.Constant))
                        for node in ast.walk(statement.value))):
            other_uses.add(statement.target.id)
            continue
        other_uses.update(node.id for node in ast.walk(statement) if isinstance(node, ast.Name))
    return {statement for statement, name in literals.items() if name not in other_uses}


def readonly_gclient_maps(statements):
    """Allow a literal dictionary referenced directly by one solution and nowhere else."""
    declarations = {}
    references = {}
    uses = {}
    for statement in statements:
        for node in ast.walk(statement):
            if isinstance(node, ast.Name):
                uses[node.id] = uses.get(node.id, 0) + 1
        if not isinstance(statement, ast.Assign) or len(statement.targets) != 1:
            continue
        target = statement.targets[0]
        if not isinstance(target, ast.Name):
            continue
        if isinstance(statement.value, ast.Dict):
            declarations[statement] = target.id
        elif target.id == 'solutions' and isinstance(statement.value, (ast.List, ast.Tuple)):
            for solution in statement.value.elts:
                if isinstance(solution, ast.Dict):
                    for key, value in zip(solution.keys, solution.values):
                        if (isinstance(key, ast.Constant) and key.value in ('custom_vars', 'custom_deps')
                                and isinstance(value, ast.Name)):
                            references[value.id] = references.get(value.id, 0) + 1
    return {statement for statement, name in declarations.items()
            if references.get(name) == 1 and uses[name] == 2}


def gclient_checkout_android(value, gclient):
    if value is True or value == 'True':
        return True
    if value is False or value == 'False':
        return False
    raise ValueError(f'Unsupported checkout_android value in {gclient}')


@contextmanager
def pinned_deps_file(checkout, pin, filename, fetch_url, *, query=None):
    """Open an exact DEPS blob locally, or fetch its commit in a private repository for sync preflight."""
    revision = f'{pin}:{filename}'
    offline = dict(os.environ, GIT_NO_LAZY_FETCH='1')
    try:
        text = query('show', revision) if query is not None else git(checkout, 'show', revision, env=offline)
    except (OSError, subprocess.CalledProcessError) as error:
        if not fetch_url:
            raise ValueError(f'Cannot verify Android tool overrides against pinned DEPS: {checkout} {revision}') from error
    else:
        yield checkout, ast.parse(text)
        return
    with tempfile.TemporaryDirectory(prefix='aegis-android-deps-') as directory:
        repo = Path(directory)
        git(repo, 'init', '--bare', '-q')
        git(repo, 'remote', 'add', '--', 'origin', fetch_url)
        git(repo, 'config', 'remote.origin.promisor', 'true')
        git(repo, 'config', 'remote.origin.partialclonefilter', 'tree:0')
        git(repo, '-c', 'protocol.allow=never', '-c', 'protocol.https.allow=always',
            '-c', 'protocol.http.allow=always', '-c', 'protocol.ssh.allow=always', '-c', 'protocol.file.allow=always',
            'fetch', '--depth=1', '--no-tags', '--filter=tree:0', 'origin', pin)
        yield repo, ast.parse(git(repo, 'show', revision))


def android_deps_selectors(declarations):
    defaults = {}
    for statement in declarations.body:
        if (isinstance(statement, ast.Assign) and isinstance(statement.value, ast.Dict)
                and any(isinstance(target, ast.Name) and target.id == 'vars' for target in statement.targets)):
            defaults = {ast.literal_eval(key): value for key, value in zip(statement.value.keys, statement.value.values)}
    selectors = set()
    for mapping in (node for node in ast.walk(declarations) if isinstance(node, ast.Dict)):
        for key, expression in zip(mapping.keys, mapping.values):
            if not isinstance(key, ast.Constant) or key.value not in ('package', 'version'):
                continue
            for term in ast.walk(expression):
                if (isinstance(term, ast.Call) and isinstance(term.func, ast.Name) and term.func.id == 'Var'
                        and len(term.args) == 1 and isinstance(term.args[0], ast.Constant)):
                    selectors.add(term.args[0].value)
                elif isinstance(term, ast.Constant) and isinstance(term.value, str):
                    selectors.update(re.findall(r'(?<!\{)\{([\w-]+)\}(?!\})', term.value))
    return defaults, selectors


def verify_android_tool_versions(src, overrides, sync_source=None, protocol=None, *, selection=None,
                                 query=None, sub_query_factory=None):
    controls = {'checkout_android', 'checkout_x64', 'checkout_linux', 'checkout_pgo_profiles', 'non_git_source', 'host_cpu', 'host_os'}
    candidates = overrides.keys() - controls
    if not candidates:
        return
    pin = sync_source[0] if sync_source else read_committed_android_pin(BROWSER, 'HEAD')['commit']
    if not re.fullmatch('[0-9a-f]{40}', pin):
        raise ValueError('Invalid Android Chromium pin')
    pin_kwargs = {'query': query} if query is not None else {}
    with pinned_deps_file(src, pin, 'DEPS', sync_source and sync_source[1], **pin_kwargs) as (root, declarations):
        defaults, selectors = android_deps_selectors(declarations)
        selected = candidates & (selectors | {name for name in candidates if name.endswith(('_version', '_revision', '_package'))})
        unresolved = selected - defaults.keys()
        if unresolved:
            profile, exclusions = selection or (overrides, set())
            env = os.environ if sync_source and sync_source[1] else dict(os.environ, GIT_NO_LAZY_FETCH='1')
            inactive, _, _, _ = android_gitlink_plan(root, 'src', {}, profile, env, pinned_revision=pin, query=query)
            inactive.update(exclusions)
            for statement in declarations.body:
                if not (isinstance(statement, ast.Assign)
                        and any(isinstance(t, ast.Name) and t.id == 'recursedeps' for t in statement.targets)):
                    continue
                for entry in ast.literal_eval(statement.value):
                    raw, filename = (entry, 'DEPS') if isinstance(entry, str) else entry
                    path = PurePosixPath(raw.removeprefix('src/'))
                    if path.is_absolute() or '..' in path.parts or '/' in filename or filename in ('.', '..'):
                        raise ValueError('Unsafe recursive Android DEPS path')
                    if not unresolved:
                        break
                    if str(path) in inactive:
                        continue
                    row = (query('ls-tree', pin, '--', str(path)) if query is not None
                           else git(root, 'ls-tree', pin, '--', str(path), env=env))
                    if not row.startswith('160000 commit '):
                        continue
                    child_pin = row.split()[2]
                    url = None
                    if sync_source and sync_source[1]:
                        url = (query('config', '--blob', f'{pin}:.gitmodules', '--get', f'submodule.{path}.url')
                               if query is not None
                               else git(root, 'config', '--blob', f'{pin}:.gitmodules', '--get', f'submodule.{path}.url'))
                        url = gclient_repository_url(url, protocol)
                    child_cm = (sub_query_factory(Path(*path.parts)) if sub_query_factory is not None
                                else nullcontext(None))
                    with child_cm as child_query:
                        child_kwargs = {'query': child_query} if child_query is not None else {}
                        with pinned_deps_file(src / path, child_pin, filename, url, **child_kwargs) as (_, child):
                            child_defaults, _ = android_deps_selectors(child)
                            for name in unresolved.intersection(child_defaults):
                                defaults[name] = child_defaults[name]
                                unresolved.remove(name)
        for name in selected:
            if name not in defaults or local_gclient_value(defaults[name]) != overrides[name]:
                raise ValueError(f'Android tool override differs from pinned DEPS: {name}')


def gclient_repository_url(url, protocol=None):
    """Remove the gclient revision while preserving SSH and HTTP user information."""
    if not url:
        return url
    if not isinstance(url, str) or any(char in url for char in ('\n', '\r', '\0')):
        raise ValueError('Invalid gclient solution URL')
    if protocol and re.match(r'^[a-z]+://', url) and not url.startswith('file://'):
        if not isinstance(protocol, str) or not re.fullmatch('[a-z][a-z0-9+.-]*', protocol):
            raise ValueError('Invalid gclient protocol_override')
        url = protocol + ':' + url.split(':', 1)[1]
    if '://' in url:
        start = url.find('/', url.index('://') + 3)
        if start < 0:
            return url
    else:
        scp = re.match(r'^[^/@:]+@[^/:]+:', url)
        start = scp.end() if scp else 0
    return url[:start] + url[start:].rsplit('@', 1)[0]


def parse_gclient_configuration_bytes(raw_bytes, gclient_label, selection_only=False):
    configuration = {}
    constants = {}
    fields = {'target_os', 'target_os_only', 'target_cpu', 'target_cpu_only', 'solutions', 'hooks'}
    selected_fields = {'target_os', 'solutions'} if selection_only else fields
    statements = ast.parse(raw_bytes, filename=str(gclient_label)).body
    platform_literals = gclient_platform_literals(statements, selected_fields)
    readonly_maps = readonly_gclient_maps(statements)
    for statement in statements:
        if isinstance(statement, (ast.Assign, ast.AugAssign)):
            for node in ast.walk(statement.value):
                if isinstance(node, ast.NamedExpr) or (isinstance(node, ast.Call)
                        and not read_only_gclient_setting_call(node, constants)
                        and not (isinstance(node.func, ast.Name) and node.func.id in {'Var', 'Str'}
                                 and len(node.args) == 1 and not node.keywords)):
                    raise ValueError(f'Unsupported gclient selection statement: {gclient_label}:{statement.lineno}')
        if isinstance(statement, (ast.Assign, ast.AugAssign)) and any(
                isinstance(node, ast.Name) and node.id in selected_fields for node in ast.walk(statement.value)):
            raise ValueError(f'Unsupported gclient selection alias: {gclient_label}:{statement.lineno}')
        if isinstance(statement, ast.Assign) and all(isinstance(target, ast.Name) for target in statement.targets):
            selected = selected_fields.intersection(target.id for target in statement.targets)
            if selected and len(statement.targets) != 1:
                raise ValueError(f'Unsupported gclient selection alias: {gclient_label}:{statement.lineno}')
            if selected:
                for name in selected:
                    configuration[name] = (gclient_solutions(statement.value, constants, selection_only) if name == 'solutions'
                                           else local_gclient_value(statement.value, constants))
            else:
                value = statement.value
                for target in statement.targets:
                    if isinstance(value, ast.Constant):
                        constants[target.id] = value.value
                    elif statement in readonly_maps:
                        try:
                            constants[target.id] = ast.literal_eval(value)
                        except (ValueError, TypeError):
                            constants.pop(target.id, None)
                    elif statement in platform_literals:
                        constants[target.id] = ast.literal_eval(value)
                    elif isinstance(value, ast.Name) and value.id in constants:
                        constants[target.id] = constants[value.id]
                    elif literal_environment_lookup(value) or (
                            isinstance(value, ast.Call) and read_only_gclient_setting_call(value, constants)):
                        constants[target.id] = READ_ONLY_GCLIENT_VALUE
                    else:
                        constants.pop(target.id, None)
        elif isinstance(statement, ast.Assign) and apply_gclient_solution_override(configuration, statement, constants, selection_only):
            continue
        elif isinstance(statement, ast.AugAssign) and isinstance(statement.target, ast.Name) and isinstance(statement.op, ast.Add):
            name = statement.target.id
            if name not in selected_fields:
                constants.pop(name, None)
                continue
            if name not in configuration or not isinstance(configuration[name], (list, tuple)):
                raise ValueError(f'Unsupported gclient selection update: {gclient_label}:{statement.lineno}')
            if name == 'solutions':
                configuration[name] += gclient_solutions(statement.value, constants, selection_only)
            else:
                configuration[name] += local_gclient_value(statement.value, constants)
        elif isinstance(statement, (ast.Import, ast.ImportFrom)):
            aliases = {entry.asname or entry.name.split('.')[0] for entry in statement.names}
            if '*' in aliases or aliases.intersection(selected_fields):
                raise ValueError(f'Unsupported gclient selection import: {gclient_label}:{statement.lineno}')
            for name in aliases:
                constants.pop(name, None)
        elif selection_only and desktop_nonselection_update(statement):
            continue
        elif isinstance(statement, ast.If) and unrelated_gclient_conditional(statement, selected_fields, selection_only, constants):
            for node in ast.walk(statement):
                if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
                    constants.pop(node.id, None)
        elif not (isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Constant)
                  and isinstance(statement.value.value, str)):
            raise ValueError(f'Unsupported gclient selection statement: {gclient_label}:{statement.lineno}')
    return configuration


def read_gclient_configuration(gclient, selection_only=False):
    if not gclient.is_file():
        return {}
    return parse_gclient_configuration_bytes(gclient.read_bytes(), gclient, selection_only=selection_only)


def android_gclient_profile(src, sync_architecture, *, require_android=True, verify_sync=False, selection_only=False,
                           gclient_file=None, validate_tools=True, sync_source=None, configuration=None,
                           query=None, sub_query_factory=None):
    """Resolve the gclient checkout selection independently of the GN compiler host."""
    gclient = android_sync_root(src) / '.gclient' if gclient_file is None else gclient_file
    if configuration is None:
        configuration = read_gclient_configuration(gclient, selection_only)
    aliases = {'unix': 'linux', 'osx': 'mac', 'windows': 'win'}
    arch_aliases = {'aarch64': 'arm64', 'amd64': 'x64', 'x86_64': 'x64'}
    host_cpu = arch_aliases.get(sync_architecture.lower(), sync_architecture.lower())
    for field in ('target_os', 'target_cpu'):
        values = configuration.get(field, [])
        if not isinstance(values, (list, tuple)) or not all(isinstance(value, str) for value in values):
            raise ValueError(f'Expected a list or tuple of strings for gclient {field}: {gclient}')
    for field in ('target_os_only', 'target_cpu_only'):
        if not isinstance(configuration.get(field, False), bool):
            raise ValueError(f'Expected a boolean for gclient {field}: {gclient}')
    operating_systems = {aliases.get(name, name) for name in configuration.get('target_os', [])}
    architectures = set(configuration.get('target_cpu', []))
    if not configuration.get('target_os_only'):
        operating_systems.add('linux')
    if not configuration.get('target_cpu_only'):
        architectures.add(host_cpu)
    variables = {f'checkout_{name}': name in operating_systems
                 for name in ('android', 'chromeos', 'fuchsia', 'ios', 'linux', 'mac', 'win')}
    variables.update({f'checkout_{name}': name in architectures
                      for name in ('arm', 'arm64', 'x86', 'x64', 'mips', 'mips64', 'ppc', 'riscv64', 's390', 'loong64')})
    variables.update(host_os='linux', host_cpu=host_cpu, non_git_source=True)
    excluded_deps = set()
    solutions = configuration.get('solutions', [])
    src_solutions = [solution for solution in solutions if solution.get('name') == 'src']
    for solution in solutions:
        overrides = solution.get('custom_vars')
        if overrides is not None and not isinstance(overrides, dict):
            raise ValueError(f'Expected a map or null for gclient custom_vars: {gclient}')
        selection = (overrides or {}).get('checkout_android', variables['checkout_android'])
        if gclient_checkout_android(selection, gclient) and (len(solutions) != 1 or not src_solutions):
            raise ValueError(f'Android sync requires exactly one src solution as the only checkout in {gclient}')
    if src_solutions:
        solution = src_solutions[0]
        custom_vars = solution.get('custom_vars')
        custom_deps = solution.get('custom_deps')
        if custom_deps is not None and not isinstance(custom_deps, dict):
            raise ValueError(f'Expected a map or null for gclient custom_deps: {gclient}')
        if verify_sync and any(value is not None for value in (custom_deps or {}).values()):
            raise ValueError(f'Android sync does not support additional or substituted custom_deps in {gclient}')
        if verify_sync and set(custom_deps or {}).difference(ANDROID_OPTIONAL_DEPS):
            raise ValueError(f'Android sync does not support unapproved custom_deps exclusions in {gclient}')
        variables.update(custom_vars or {})
        excluded_deps = {
            path.removeprefix('src/') for path, value in (custom_deps or {}).items()
            if value is None and path in ANDROID_OPTIONAL_DEPS
        }
    variables['checkout_android'] = gclient_checkout_android(variables['checkout_android'], gclient)
    if require_android and not variables['checkout_android']:
        raise ValueError(f'Android dependencies require checkout_android in {gclient}')
    if verify_sync and variables['checkout_android']:
        if len(src_solutions) != 1 or len(configuration['solutions']) != 1:
            raise ValueError(f'Android sync requires exactly one src solution as the only checkout in {gclient}')
        solution = src_solutions[0]
        if solution.get('custom_hooks', []) != [] or configuration.get('hooks', []) != []:
            raise ValueError(f'Android sync requires unchanged Chromium DEPS hooks in {gclient}')
        if validate_tools:
            protocol = solution.get('protocol_override')
            if sync_source and sync_source[1]:
                url = solution.get('url')
                sync_source = (sync_source[0], gclient_repository_url(sync_source[1] if url is None else url, protocol))
            extra_tool_kwargs = {}
            if query is not None or sub_query_factory is not None:
                extra_tool_kwargs.update(query=query, sub_query_factory=sub_query_factory)
            verify_android_tool_versions(src, solution.get('custom_vars') or {}, sync_source, protocol,
                                         selection=(variables, excluded_deps), **extra_tool_kwargs)
        if solution.get('deps_file', 'DEPS') != 'DEPS':
            raise ValueError(f'Android sync requires the default Chromium DEPS file in {gclient}')
        if (variables['host_cpu'] != 'x64' or variables['host_os'] != 'linux'
                or not (variables['non_git_source'] is True or variables['non_git_source'] == 'True')):
            raise ValueError(f'Android sync requires host_cpu=x64, host_os=linux and non_git_source=true in {gclient}')
        if not all(variables[key] is True or variables[key] == 'True' for key in ('checkout_linux', 'checkout_x64')):
            raise ValueError(f'Android sync requires checkout_linux and checkout_x64 host dependencies in {gclient}')
    return variables, excluded_deps


def verify_generated_android_gn_args(checkout, declarations, variables, evaluate, *, generated_bytes=None):
    output = declarations.get('gclient_gn_args_file')
    arguments = declarations.get('gclient_gn_args')
    if output is None and arguments is None:
        return None
    if output is None or arguments is None:
        raise ValueError('Incomplete Android gclient GN declarations in Chromium DEPS')
    relative = PurePosixPath(ast.literal_eval(output))
    if relative.parts[:1] != ('src',) or '..' in relative.parts or len(relative.parts) < 2:
        raise ValueError(f'Unsafe Android gclient GN configuration path: {relative}')
    path = checkout.joinpath(*relative.parts[1:])
    if generated_bytes is None:
        if path.is_symlink() or not path.is_file() or path.resolve() != path:
            raise ValueError(f'Missing or unsafe generated Android gclient GN configuration: {path}')
        generated = path.read_bytes()
    else:
        generated = generated_bytes

    defaults = declarations['vars']
    names = ast.literal_eval(arguments)
    defaults = {ast.literal_eval(key): value for key, value in zip(defaults.keys, defaults.values)}
    expected = ["# Generated from 'DEPS'"]
    for name in names:
        default = defaults.get(name)
        selectable = name.startswith('checkout_') or name in {'cros_boards', 'cros_boards_with_qemu_images'}
        if selectable and name in variables:
            value = variables[name]
        else:
            value = local_gclient_value(default)
            if not selectable and name in variables and variables[name] != value:
                raise ValueError(f'Local override of committed Android gclient GN argument: {name}')
        literal = isinstance(default, ast.Call) and isinstance(default.func, ast.Name) and default.func.id == 'Str'
        if isinstance(value, str) and not literal:
            value = evaluate(ast.parse(value, mode='eval').body)
        if isinstance(value, bool):
            rendered = str(value).lower()
        elif isinstance(value, str):
            rendered = '"' + value.replace('\\', '\\\\').replace('"', '\\"').replace('$', '\\$') + '"'
        else:
            raise ValueError(f'Unsupported value for Android gclient GN argument: {name}')
        expected.append(f'{name} = {rendered}')
    if generated != '\n'.join(expected).encode('utf-8'):
        raise ValueError(f'Generated Android gclient GN configuration differs from Chromium DEPS: {path}')
    return hashlib.sha256(generated).hexdigest()


def _make_deps_evaluator(variables):
    resolving = set()

    def evaluate(node):
        if isinstance(node, ast.Name):
            if node.id not in variables:
                return node.id
            value = variables[node.id]
            if isinstance(value, str):
                if node.id in resolving:
                    raise ValueError('Recursive Android gclient dependency condition: ' + node.id)
                resolving.add(node.id)
                try:
                    return evaluate(ast.parse(value, mode='eval').body)
                finally:
                    resolving.remove(node.id)
            return value
        if isinstance(node, ast.Constant) and (node.value is None or isinstance(node.value, (bool, str))):
            return node.value
        if isinstance(node, ast.Tuple):
            return tuple(evaluate(item) for item in node.elts)
        if isinstance(node, ast.BoolOp):
            values = [evaluate(item) for item in node.values]
            if not all(isinstance(value, bool) for value in values):
                raise ValueError('Android gclient logical operands must be Boolean')
            return all(values) if isinstance(node.op, ast.And) else any(values)
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            value = evaluate(node.operand)
            if not isinstance(value, bool):
                raise ValueError('Android gclient logical operands must be Boolean')
            return not value
        if isinstance(node, ast.Compare) and len(node.ops) == 1:
            if isinstance(node.ops[0], ast.Eq):
                return evaluate(node.left) == evaluate(node.comparators[0])
            if isinstance(node.ops[0], ast.NotEq):
                return evaluate(node.left) != evaluate(node.comparators[0])
            if isinstance(node.ops[0], ast.In):
                return evaluate(node.left) in evaluate(node.comparators[0])
        raise ValueError('Unsupported Android gclient dependency condition: ' + ast.unparse(node))

    return evaluate


def android_gitlink_plan(checkout, gclient_path, inherited, profile, env, *, pinned_revision=None, generated_bytes=None,
                         query=None):
    """Read the checked-in Git dependency metadata for the Linux Android configuration."""
    revision = pinned_revision or 'HEAD'
    modules = ConfigParser(interpolation=None, strict=False)
    has_gitmodules = (query('ls-tree', revision, '--', '.gitmodules') if query is not None
                      else git(checkout, 'ls-tree', revision, '--', '.gitmodules', env=env))
    if has_gitmodules:
        modules_text = (query('show', f'{revision}:.gitmodules') if query is not None
                        else git(checkout, 'show', f'{revision}:.gitmodules', env=env))
        modules.read_string(modules_text)
    variables = {}
    recursedeps = set()
    declarations = {}
    has_deps = (query('ls-tree', revision, '--', 'DEPS') if query is not None
                else git(checkout, 'ls-tree', revision, '--', 'DEPS', env=env))
    if has_deps:
        deps_text = (query('show', f'{revision}:DEPS') if query is not None
                     else git(checkout, 'show', f'{revision}:DEPS', env=env))
        deps = ast.parse(deps_text)
        for statement in deps.body:
            if not isinstance(statement, ast.Assign):
                continue
            names = {target.id for target in statement.targets if isinstance(target, ast.Name)}
            for name in names & {'vars', 'deps', 'gclient_gn_args_file', 'gclient_gn_args'}:
                declarations[name] = statement.value
            if 'vars' in names and isinstance(statement.value, ast.Dict):
                variables.update({ast.literal_eval(key): value.value
                                  for key, value in zip(statement.value.keys, statement.value.values)
                                  if isinstance(value, ast.Constant) and isinstance(value.value, (bool, str))})
            if 'recursedeps' in names:
                for entry in ast.literal_eval(statement.value):
                    path = entry[0] if isinstance(entry, (list, tuple)) else entry
                    recursedeps.add(path.removeprefix(gclient_path + '/'))
    variables.update(inherited)
    variables.update(profile)
    evaluate = _make_deps_evaluator(variables)

    optional = set()
    for name in modules.sections():
        if not name.startswith('submodule '):
            continue
        module = modules[name]
        condition = module.get('gclient-condition')
        if condition and not evaluate(ast.parse(condition, mode='eval').body):
            optional.add(module['path'])
        if module.getboolean('gclient-recursedeps', fallback=False):
            recursedeps.add(module['path'])
    generated = None
    if gclient_path == 'src' and (pinned_revision is None or generated_bytes is not None):
        generated = verify_generated_android_gn_args(checkout, declarations, variables, evaluate,
                                                     generated_bytes=generated_bytes)
    return optional, recursedeps, variables, generated


def android_dependency_digest(src, browser, product_commit=None, *, require_sync_marker=True):
    product_commit = product_commit or git(browser, 'rev-parse', 'HEAD')
    rules = git(browser, 'show', f'{product_commit}:./config/source-identity-excludes', binary=True)
    with tempfile.TemporaryDirectory(prefix='aegis-android-ignores-') as directory:
        excludes = Path(directory) / 'source-identity-excludes'
        excludes.write_bytes(rules)
        pin = read_committed_android_pin(browser, product_commit)
        if require_sync_marker:
            architecture = android_sync_architecture(src, pin['commit'])
        else:
            android_gclient_profile(src, 'x64', verify_sync=True, sync_source=(pin['commit'], None))
            architecture = 'x64'
        return digest_android_git_checkouts(src, excludes, architecture, pin['commit'])


def trusted_ignored_android_directories(checkout, directories, tracked, env):
    if not directories:
        return set()
    records = iter(git_records(checkout, 'check-ignore', '--no-index', '-v', '-z', '--stdin',
                               stdin=b'\0'.join(directories) + b'\0', env=env, allowed_status=(0, 1)))
    return {path.rstrip(b'/') + b'/' for origin, _, rule, path in zip(records, records, records, records, strict=True)
            if origin in tracked and not rule.startswith(b'!')}


def verify_android_ignore_sources(checkout, paths, env):
    files = ('.gitignore', ':(glob)**/.gitignore', *(p for p in paths if p != '.'))
    tracked = set(git_records(checkout, 'ls-files', '--cached', '-z', '--', *files, env=env))
    prune = ()
    if (checkout / 'out').is_dir() and trusted_ignored_android_directories(checkout, [b'out/'], tracked, env):
        prune = ('--exclude=/out/',)
    untracked = list(git_records(checkout, 'ls-files', '--others', '-z', *prune, '--', *files, env=env))
    if not untracked:
        return
    explained = set()
    for start in range(0, len(untracked), 64):
        batch = untracked[start:start + 64]
        parents = [item.rsplit(b'/', 1)[0] + b'/' for item in batch if b'/' in item]
        explained.update(trusted_ignored_android_directories(checkout, parents, tracked, env))
    for path in untracked:
        if b'/' in path and path.rsplit(b'/', 1)[0] + b'/' in explained:
            continue
        raise ValueError(f'Untracked Android ignore rule can hide build inputs: {checkout / os.fsdecode(path)}')


def _verify_checkout_worktree_and_blobs(checkout, paths, absent, excludes, offline):
    status = git(checkout, '-c', 'core.fileMode=true', '-c', 'core.symlinks=true', 'status', '--porcelain=v2', '-z',
                 '--untracked-files=no', '--ignore-submodules=dirty', '--', *paths, env=offline)
    drift = [entry for entry in status.split('\0') if entry and not (
        entry.startswith('1 .D ') and entry.split(' ', 8)[8] in absent)]
    verify_android_ignore_sources(checkout, paths, offline)
    untracked = git_records(checkout, 'ls-files', '--others', '--exclude-per-directory=.gitignore',
                            f'--exclude-from={excludes}', '-z', '--', *paths, env=offline)
    drift.extend('? ' + os.fsdecode(path) for path in untracked)
    if drift:
        raise ValueError(f'Android source or Git dependencies differ from the pinned checkout: {checkout}\n'
                         + '\n'.join(drift))
    head_commit = None
    crlf_helper = None
    with ExitStack() as crlf_stack:
        crlf_query = None
        for row in git_records(checkout, 'ls-tree', '-rz', 'HEAD', env=offline):
            metadata, relative = row.split(b'\t', 1)
            mode, kind, oid = metadata.split()
            if kind != b'blob':
                continue
            rel_str = os.fsdecode(relative)
            path = checkout / rel_str
            info = path.lstat()
            digest = hashlib.new('sha1' if len(oid) == 40 else 'sha256', usedforsecurity=False)
            if mode == b'120000' and stat.S_ISLNK(info.st_mode):
                payload = os.fsencode(os.readlink(path))
                digest.update(f'blob {len(payload)}\0'.encode() + payload)
            elif mode in (b'100644', b'100755') and stat.S_ISREG(info.st_mode):
                if bool(info.st_mode & stat.S_IXUSR) != (mode == b'100755'):
                    raise ValueError(f'Android tracked build input has a different executable mode: {path}')
                digest.update(f'blob {info.st_size}\0'.encode())
                with path.open('rb') as stream:
                    for chunk in iter(lambda: stream.read(1024 * 1024), b''):
                        digest.update(chunk)
            else:
                raise ValueError(f'Android tracked build input has an unexpected file type: {path}')
            if digest.hexdigest().encode() != oid:
                matched_crlf = False
                if mode in (b'100644', b'100755'):
                    if crlf_query is None:
                        ci_dir = str(Path(__file__).resolve().parent)
                        if ci_dir not in sys.path:
                            sys.path.insert(0, ci_dir)
                        from android_cipd import committed_crlf_bytes, committed_git_query, source_query
                        crlf_helper = committed_crlf_bytes
                        head_commit = git(checkout, 'rev-parse', 'HEAD', env=offline)
                        crlf_query = crlf_stack.enter_context(
                            committed_git_query(source_query(checkout, git_executable()), head_commit))
                    expanded = crlf_helper(crlf_query, rel_str, oid)
                    if expanded is not None:
                        expected_digest = hashlib.new('sha1' if len(oid) == 40 else 'sha256', usedforsecurity=False)
                        expected_digest.update(f'blob {len(expanded)}\0'.encode() + expanded)
                        matched_crlf = digest.digest() == expected_digest.digest()
                if not matched_crlf:
                    raise ValueError(f'Android tracked build input bytes differ from HEAD: {path}')


def digest_android_git_checkouts(src, excludes, sync_architecture, chromium_pin):
    offline = dict(os.environ, GIT_NO_LAZY_FETCH='1')
    populated = {}
    generated_gn_digest = None
    profile, excluded_deps = android_gclient_profile(src, sync_architecture, verify_sync=True,
                                                       sync_source=(chromium_pin, None))

    def verify_checkout(checkout, inherited, *, synced, excluded=None):
        nonlocal generated_gn_digest
        absent = set()
        if synced:
            relative_checkout = checkout.relative_to(src)
            gclient_path = (Path('src') / relative_checkout).as_posix()
            optional, recursedeps, variables, generated = android_gitlink_plan(
                checkout, gclient_path, inherited, profile, offline)
            if checkout == src:
                generated_gn_digest = generated
        else:
            optional, recursedeps, variables = set(), set(), inherited
        if checkout == src:
            optional.update(excluded_deps & {'third_party/wayland-protocols/gtk', 'third_party/wayland-protocols/kde'})
        gitlinks = []
        for row in git_records(checkout, 'ls-tree', '-rz', 'HEAD', env=offline):
            if row.startswith(b'160000 '):
                gitlinks.append(os.fsdecode(row))
            elif row.startswith(b'120000 '):
                link = checkout / os.fsdecode(row.split(b'\t', 1)[1])
                if not link.is_symlink():
                    raise ValueError(f'Android tracked symlink is not a symlink on disk: {link}')
        for record in gitlinks:
            metadata, relative = record.split('\t', 1)
            if relative == excluded:
                continue
            dependency = checkout / relative
            if dependency.is_symlink() or dependency.resolve() != dependency:
                raise ValueError(f'Android Git dependency must use its real checkout path: {dependency}')
            if not dependency.exists() or (dependency.is_dir() and not any(dependency.iterdir())):
                if synced and relative not in optional:
                    raise ValueError(f'Missing required Android Git dependency: {dependency}')
                absent.add(relative)
                continue
            expected = metadata.split()[2]
            if not (dependency / '.git').exists():
                cipd = dependency / 'cipd'
                if (checkout == src and relative == 'third_party/gperf' and relative in optional and cipd.is_dir()
                        and not cipd.is_symlink() and tuple(dependency.iterdir()) == (cipd,)):
                    continue
                raise ValueError(f'Android Git dependency is populated without a Git checkout: {dependency}')
            identity = git(dependency, 'rev-parse', '--show-toplevel', 'HEAD', env=offline).splitlines()
            if identity != [str(dependency), expected]:
                raise ValueError(f'Android Git dependencies differ from the pinned checkout: {dependency}')
            populated[dependency.relative_to(src).as_posix()] = expected
            verify_checkout(dependency, variables, synced=relative in recursedeps)
        paths = ('.', f':(exclude){excluded}') if excluded else ('.',)
        _verify_checkout_worktree_and_blobs(checkout, paths, absent, excludes, offline)

    verify_checkout(src, {}, synced=True, excluded='v8')
    verify_checkout(src / 'v8', {}, synced=False)
    state = {'checkouts': populated, 'profile': profile, 'syncHostCpu': sync_architecture,
             'gclientGnArgsSha256': generated_gn_digest, 'excludedDeps': sorted(excluded_deps)}
    return hashlib.sha256(json.dumps(state, sort_keys=True).encode()).hexdigest()


def _gcs_role_for_object(destination, object_name, node_destinations, host_sysroot):
    for role, target in node_destinations.items():
        if destination == target:
            return role
    if destination == host_sysroot['destination']:
        return host_sysroot['role']
    if destination == 'src/buildtools/linux64-format':
        return 'clang-format'
    if destination == 'src/third_party/rust-toolchain':
        return 'rust'
    if destination == 'src/third_party/llvm-build/Release+Asserts':
        leaf = Path(object_name).name
        if leaf.startswith(('clang-android-runtime', 'clangrt-')):
            return 'clang-runtime'
        if leaf.startswith('clang-') and not leaf.startswith(('clang-tidy-', 'clang-format-', 'clangd-')):
            return 'clang'
        return 'llvm-extra'
    slug = re.sub(r'[^a-z0-9]+', '-', destination.removeprefix('src/').lower()).strip('-')
    return slug if slug and slug[0].isalpha() else f'gcs-{slug or "object"}'


def _validate_gcs_output_file(raw):
    if raw is None:
        return None
    if (not isinstance(raw, str) or not raw or '/' in raw or '\\' in raw
            or raw in ('.', '..') or any(ch in raw for ch in ('\x00', '\n', '\r'))):
        raise ValueError(f'Invalid GCS output_file in DEPS: {raw!r}')
    return raw


def _selected_gcs_objects_from_deps(deps_text, profile_vars, excluded_deps, node_destinations, host_sysroot):
    allowed_destinations = {
        'src/third_party/llvm-build/Release+Asserts',
        'src/third_party/rust-toolchain',
        'src/buildtools/linux64-format',
        *node_destinations.values(),
        host_sysroot['destination'],
    }
    parsed = ast.parse(deps_text)
    variables = {}
    deps_node = None
    for statement in parsed.body:
        if not isinstance(statement, ast.Assign):
            continue
        names = {target.id for target in statement.targets if isinstance(target, ast.Name)}
        if 'vars' in names and isinstance(statement.value, ast.Dict):
            variables.update({ast.literal_eval(key): value.value
                              for key, value in zip(statement.value.keys, statement.value.values)
                              if isinstance(value, ast.Constant) and isinstance(value.value, (bool, str))})
        if 'deps' in names and isinstance(statement.value, ast.Dict):
            deps_node = statement.value
    variables.update(profile_vars)
    evaluate = _make_deps_evaluator(variables)
    objects = []
    if deps_node is not None:
        for key_node, val_node in zip(deps_node.keys, deps_node.values):
            destination = local_gclient_value(key_node)
            if (not isinstance(destination, str) or destination not in allowed_destinations
                    or destination.removeprefix('src/') in excluded_deps):
                continue
            if not isinstance(val_node, ast.Dict):
                continue
            entry = local_gclient_value(val_node)
            if entry.get('dep_type') != 'gcs':
                continue
            condition = entry.get('condition')
            if condition and not evaluate(ast.parse(condition, mode='eval').body):
                continue
            bucket = entry['bucket']
            for item in entry.get('objects', ()):
                item_cond = item.get('condition')
                if item_cond and not evaluate(ast.parse(item_cond, mode='eval').body):
                    continue
                object_name = item['object_name']
                role = _gcs_role_for_object(destination, object_name, node_destinations, host_sysroot)
                record = {
                    'destination': destination,
                    'bucket': bucket,
                    'role': role,
                    'objectName': object_name,
                    'sha256': item['sha256sum'],
                    'generation': item['generation'],
                    'size': item['size_bytes'],
                }
                output_file = _validate_gcs_output_file(item.get('output_file'))
                if output_file is not None:
                    record['outputFile'] = output_file
                objects.append(record)
    return objects


def admit_android_sync(site, *, lock_fd=8, site_id, browser=BROWSER, product_commit):
    """Authenticate donor Android checkout, generated files, Git dependencies and GCS archives under site lock."""
    ci_dir = str(Path(__file__).resolve().parent)
    if ci_dir not in sys.path:
        sys.path.insert(0, ci_dir)
    from android_cipd import (
        DAWN, GCLIENT_ARGS, REQUIRED_GENERATED_FILES, check_site_lock, site_coordination_id, stream_digest,
    )
    from android_build_snapshot import (
        LINUX_HOST_SYSROOT, NODE_GCS_DESTINATIONS, donor_git, is_digest, open_directories, open_directory,
        open_regular, read_package_pins, validate_sync_admission,
    )

    site = Path(site).resolve(strict=True)
    browser = Path(browser).resolve(strict=True)
    check_site_lock(site, lock_fd)
    if not is_digest(site_id, 32) or site_id != site_coordination_id(site):
        raise ValueError('Android sync admission differs from this site coordination ID')
    if not is_digest(product_commit, 40):
        raise ValueError('Android sync admission requires a 40-character product commit')
    pin = read_committed_android_pin(browser, product_commit)
    chromium_base = pin['commit']
    if not is_digest(chromium_base, 40):
        raise ValueError('Invalid committed Android Chromium pin')

    source_path = site / 'src'
    source_stat = source_path.lstat()
    if not stat.S_ISDIR(source_stat.st_mode):
        raise ValueError('Android sync admission requires the physical registered source')

    with open_directory(site) as site_dir_fd, open_directory('src', parent=site_dir_fd, expected=source_stat) as root_fd:
        with open_regular('.gclient', parent=site_dir_fd) as gclient_stream:
            gclient_bytes = gclient_stream.read()
        gclient_sha = hashlib.sha256(gclient_bytes).hexdigest()
        with open_regular('.aegis-android-sync-architecture', parent=site_dir_fd) as receipt_stream:
            receipt_bytes = receipt_stream.read()
        sync_receipt_sha = hashlib.sha256(receipt_bytes).hexdigest()

        configuration = parse_gclient_configuration_bytes(gclient_bytes, site / '.gclient')
        sync_config_sha = android_sync_configuration_sha256(source_path, 'x64', configuration=configuration)
        expected_receipt = f'v3 x64 {chromium_base} {source_stat.st_dev}:{source_stat.st_ino} {sync_config_sha}'
        if receipt_bytes.decode('ascii', errors='strict').strip() != expected_receipt:
            raise ValueError('Android sync architecture receipt differs from the locked donor checkout')

        @contextmanager
        def open_donor_repo(rel_checkout):
            with ExitStack() as sub_stack:
                dep_fd = (root_fd if not rel_checkout.parts
                          else open_directories(sub_stack, root_fd, rel_checkout.parts))
                git_entry = os.stat('.git', dir_fd=dep_fd, follow_symlinks=False)
                with donor_git(root_fd, dep_fd, source_path, rel_checkout, git_entry) as (dep_query, _, _):
                    yield dep_query

        with open_donor_repo(Path()) as src_query, open_donor_repo(Path('v8')) as v8_query:
            donor_head = src_query('rev-parse', '--verify', 'HEAD^{commit}')
            deps_text = src_query('show', f'{chromium_base}:DEPS')
            donor_v8_head = v8_query('rev-parse', '--verify', 'HEAD^{commit}')
            profile_vars, excluded_deps = android_gclient_profile(
                source_path, 'x64', verify_sync=True, sync_source=(chromium_base, None),
                configuration=configuration, query=src_query, sub_query_factory=open_donor_repo)

            generated_files = {}
            gclient_args_bytes = None
            for rel_path in sorted(REQUIRED_GENERATED_FILES):
                sub_rel = Path(rel_path).relative_to('src')
                with ExitStack() as stack:
                    parent_fd = open_directories(stack, root_fd, sub_rel.parent.parts)
                    with open_regular(sub_rel.name, parent=parent_fd) as gen_stream:
                        data = gen_stream.read()
                generated_files[rel_path] = hashlib.sha256(data).hexdigest()
                if rel_path == GCLIENT_ARGS:
                    gclient_args_bytes = data

            offline = dict(os.environ, GIT_NO_LAZY_FETCH='1')
            _, _, _, verified_gn_sha = android_gitlink_plan(
                source_path, 'src', {}, profile_vars, offline,
                pinned_revision=chromium_base, generated_bytes=gclient_args_bytes, query=src_query)
            if verified_gn_sha is not None and verified_gn_sha != generated_files[GCLIENT_ARGS]:
                raise ValueError('Generated gclient_args.gni digest differs from Chromium DEPS')

            git_dependencies = {}

            def collect_git_deps(rel_checkout, query_fn, revision, inherited, *, synced):
                checkout_label = source_path / rel_checkout
                if synced:
                    gclient_path = (Path('src') / rel_checkout).as_posix()
                    optional, recursedeps, child_vars, _ = android_gitlink_plan(
                        checkout_label, gclient_path, inherited, profile_vars, offline,
                        pinned_revision=revision, query=query_fn)
                else:
                    optional, recursedeps, child_vars = set(), set(), inherited
                if not rel_checkout.parts:
                    optional.update(excluded_deps & {'third_party/wayland-protocols/gtk', 'third_party/wayland-protocols/kde'})
                tree_output = query_fn('ls-tree', '-rz', revision, raw=True)
                for row in (tree_output.split(b'\0')[:-1] if tree_output else ()):
                    if not row.startswith(b'160000 '):
                        continue
                    metadata, rel_bytes = row.split(b'\t', 1)
                    relative = os.fsdecode(rel_bytes)
                    sub_rel = PurePosixPath(relative)
                    if sub_rel.is_absolute() or '..' in sub_rel.parts or not sub_rel.parts:
                        raise ValueError(f'Unsafe Android Git gitlink path: {relative}')
                    if not rel_checkout.parts and relative == 'v8':
                        continue
                    dep_rel = rel_checkout / Path(*sub_rel.parts)
                    dep_label = source_path / dep_rel
                    expected_oid = os.fsdecode(metadata.split()[2])
                    with ExitStack() as dep_stack:
                        parent_fd = open_directories(dep_stack, root_fd, dep_rel.parent.parts)
                        try:
                            dep_stat = os.stat(dep_rel.name, dir_fd=parent_fd, follow_symlinks=False)
                        except FileNotFoundError:
                            if synced and relative not in optional:
                                raise ValueError(f'Missing required Android Git dependency: {dep_label}')
                            continue
                        if not stat.S_ISDIR(dep_stat.st_mode):
                            raise ValueError(f'Android Git dependency must use its real checkout path: {dep_label}')
                        dep_fd = dep_stack.enter_context(open_directory(dep_rel.name, parent=parent_fd, expected=dep_stat))
                        entries = os.listdir(dep_fd)
                        if not entries:
                            if synced and relative not in optional:
                                raise ValueError(f'Missing required Android Git dependency: {dep_label}')
                            continue
                        try:
                            dep_git_entry = os.stat('.git', dir_fd=dep_fd, follow_symlinks=False)
                        except FileNotFoundError:
                            if (not rel_checkout.parts and relative == 'third_party/gperf' and relative in optional
                                    and entries == ['cipd']):
                                cipd_entry = os.stat('cipd', dir_fd=dep_fd, follow_symlinks=False)
                                if stat.S_ISDIR(cipd_entry.st_mode):
                                    continue
                            raise ValueError(f'Android Git dependency is populated without a Git checkout: {dep_label}')
                        with donor_git(root_fd, dep_fd, source_path, dep_rel, dep_git_entry) as (dep_query, _, _):
                            actual_head = dep_query('rev-parse', '--verify', 'HEAD^{commit}')
                            if actual_head != expected_oid:
                                raise ValueError(f'Android Git dependency differs from pinned gitlink: {dep_label}')
                            dep_key = 'src/' + dep_rel.as_posix()
                            git_dependencies[dep_key] = expected_oid
                            collect_git_deps(dep_rel, dep_query, expected_oid, child_vars,
                                             synced=relative in recursedeps)

            collect_git_deps(Path(), src_query, chromium_base, {}, synced=True)
            collect_git_deps(Path('v8'), v8_query, donor_v8_head, {}, synced=False)
            pins = read_package_pins(chromium_base)
            if 'dawn' in pins and git_dependencies.get(DAWN) != pins['dawn']['revision']:
                raise ValueError('Android sync admission must select the pinned Dawn Git revision')

            gcs_objects = _selected_gcs_objects_from_deps(
                deps_text, profile_vars, excluded_deps, NODE_GCS_DESTINATIONS, LINUX_HOST_SYSROOT)

    admission = {
        'schemaVersion': 1,
        'productCommit': product_commit,
        'siteId': site_id,
        'chromiumBase': chromium_base,
        'donorHead': donor_head,
        'donorV8Head': donor_v8_head,
        'sourceDevice': source_stat.st_dev,
        'sourceInode': source_stat.st_ino,
        'syncHostCpu': 'x64',
        'syncReceiptSha256': sync_receipt_sha,
        'gclientSha256': gclient_sha,
        'syncConfigSha256': sync_config_sha,
        'gclientArgsSha256': generated_files[GCLIENT_ARGS],
        'generatedFiles': generated_files,
        'gitDependencies': git_dependencies,
        'gcsObjects': gcs_objects,
    }
    validate_sync_admission(site, admission, product_commit)
    check_site_lock(site, lock_fd)
    return admission


def verify_android_private_deps(job, *, admission, browser=BROWSER, product_commit):
    """Verify every copied Git dependency and generated file inside the private snapshot job."""
    ci_dir = str(Path(__file__).resolve().parent)
    if ci_dir not in sys.path:
        sys.path.insert(0, ci_dir)
    from android_cipd import BUILD_INPUTS, REQUIRED_GENERATED_FILES, stream_digest
    from android_build_snapshot import (
        is_digest, open_directory, open_regular, read_private_context, receipt_admission_binding, receipt_digest,
        selected_gcs_destinations, selected_git_dependencies, source_identity, validate_generated_files,
        validate_sync_admission,
    )

    job = Path(job).resolve(strict=True)
    browser = Path(browser).resolve(strict=True)
    if not is_digest(product_commit, 40) or admission.get('productCommit') != product_commit:
        raise ValueError('Private Android dependency verification differs from the product commit')
    origin = read_private_context(job)
    if origin.get('syncAdmission') != admission:
        raise ValueError('Private Android dependency verification differs from sealed origin admission')
    validate_sync_admission(Path(origin['site']), admission, product_commit, retained=True)

    private_src = job / 'src'
    private_stat = private_src.lstat()
    if not stat.S_ISDIR(private_stat.st_mode) or private_src.resolve() != private_src:
        raise ValueError('Private Android dependency verification requires a physical source directory')
    with open_directory(job) as job_fd, open_directory('src', parent=job_fd, expected=private_stat) as src_fd:
        with open_regular('.gclient', parent=job_fd) as gclient_stream:
            if stream_digest(gclient_stream).hex() != admission['gclientSha256']:
                raise ValueError('Private .gclient differs from admitted donor configuration')
        validate_generated_files(src_fd, admission, private=True)

    selected = selected_git_dependencies(admission)
    authenticated_overlays = {
        'out',
        *(Path(p).relative_to('src').as_posix() for p in REQUIRED_GENERATED_FILES),
        *(Path(p).relative_to('src').as_posix() for p in selected_gcs_destinations(admission)),
        *(Path(p).relative_to('src').as_posix()
          for p in json.loads(BUILD_INPUTS.read_text(encoding='utf-8'))
          if p.startswith('src/')),
    }
    rules = git(browser, 'show', f'{product_commit}:./config/source-identity-excludes', binary=True)
    offline = dict(os.environ, GIT_NO_LAZY_FETCH='1')
    with tempfile.TemporaryDirectory(prefix='aegis-private-ignores-') as temp_dir:
        excludes = Path(temp_dir) / 'source-identity-excludes'
        excludes.write_bytes(rules)

        def verify_private_git_checkout(checkout, checkout_rel, populated_subrepos):
            overlay_children = set()
            for item in authenticated_overlays:
                if not checkout_rel:
                    if not any(item == sub or item.startswith(sub + '/') for sub in populated_subrepos):
                        overlay_children.add(item)
                elif item.startswith(checkout_rel + '/'):
                    rel_item = Path(item).relative_to(checkout_rel).as_posix()
                    if not any(rel_item == sub or rel_item.startswith(sub + '/') for sub in populated_subrepos):
                        overlay_children.add(rel_item)
            excluded_paths = sorted(set(populated_subrepos) | overlay_children)
            paths = ('.', *(f':(exclude){child}' for child in excluded_paths))
            absent = set()
            for row in git_records(checkout, 'ls-tree', '-rz', 'HEAD', env=offline):
                if row.startswith(b'160000 '):
                    sub_rel = os.fsdecode(row.split(b'\t', 1)[1])
                    if sub_rel not in populated_subrepos:
                        absent.add(sub_rel)
            _verify_checkout_worktree_and_blobs(checkout, paths, absent, excludes, offline)

        v8_checkout = private_src / 'v8'
        if v8_checkout.is_symlink() or not v8_checkout.is_dir() or v8_checkout.resolve() != v8_checkout:
            raise ValueError(f'Missing physical private V8 checkout: {v8_checkout}')
        v8_subrepos = [
            Path(other).relative_to('v8').as_posix()
            for other in selected
            if other.as_posix().startswith('v8/')
        ]
        src_subrepos = ['v8', *(dep_rel.as_posix() for dep_rel in selected
                                if not dep_rel.as_posix().startswith('v8/'))]
        verify_private_git_checkout(private_src, '', src_subrepos)
        verify_private_git_checkout(v8_checkout, 'v8', v8_subrepos)

        for dep_rel, expected_rev in sorted(selected.items()):
            checkout = private_src / dep_rel
            if checkout.is_symlink() or not checkout.is_dir() or checkout.resolve() != checkout:
                raise ValueError(f'Missing physical private Git dependency: {checkout}')
            identity = git(checkout, 'rev-parse', '--show-toplevel', 'HEAD', env=offline).splitlines()
            if identity != [str(checkout), expected_rev]:
                raise ValueError(f'Private Git dependency differs from admitted revision: {checkout}')
            nested_prefix = dep_rel.as_posix() + '/'
            nested_children = [
                Path(other).relative_to(dep_rel).as_posix()
                for other in selected
                if other != dep_rel and other.as_posix().startswith(nested_prefix)
            ]
            verify_private_git_checkout(checkout, dep_rel.as_posix(), nested_children)

    return {
        **receipt_admission_binding(admission),
        **source_identity(job),
        'schemaVersion': 1,
        'privateSourceDevice': private_stat.st_dev,
        'privateSourceInode': private_stat.st_ino,
        'gitDependenciesSha256': receipt_digest(admission['gitDependencies']),
    }


class _GcsHttpsRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parsed = urllib.parse.urlsplit(newurl)
        host = (parsed.hostname or '').lower()
        if parsed.scheme != 'https' or not (
            host == 'storage.googleapis.com' or host.endswith('.googleusercontent.com')
        ):
            raise ValueError(f'Disallowed GCS redirect target: {newurl}')
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _is_executable_payload(path, item, *, source_mode=0, meta_executable=False):
    if meta_executable or bool(source_mode & 0o100) or item.get('role') == 'clang-format':
        return True
    with path.open('rb') as stream:
        magic = stream.read(4)
    return magic == b'\x7fELF' or magic.startswith(b'#!')


def _stage_gcs_archive(item, donor_site, archives, staged_archive, *, reserve, job):
    from android_cipd import require_free_space, stream_digest
    from android_build_snapshot import open_directories, open_directory, open_regular

    safe_object = item['objectName'].replace('/', '_')
    leaf = Path(item['objectName']).name
    output_file = _validate_gcs_output_file(item.get('outputFile'))
    expected_size = item['size']
    expected_sha = item['sha256']
    source_mode = 0

    def copy_from_fd(dir_fd, names):
        nonlocal source_mode
        for name in dict.fromkeys(names):
            try:
                src_stream = open_regular(name, parent=dir_fd)
            except (FileNotFoundError, ValueError):
                continue
            with src_stream:
                entry = os.fstat(src_stream.fileno())
                if entry.st_size != expected_size:
                    raise ValueError(f"GCS archive size mismatch for {item['destination']}")
                source_mode = entry.st_mode
                require_free_space(job, reserve, incoming=expected_size)
                with staged_archive.open('wb') as dst_stream:
                    actual_sha = stream_digest(src_stream, dst_stream, size=expected_size).hex()
            if actual_sha != expected_sha:
                staged_archive.unlink(missing_ok=True)
                raise ValueError(f"GCS archive SHA-256 mismatch for {item['destination']}")
            return True
        return False

    archive_candidates = (expected_sha, safe_object, leaf, *((output_file,) if output_file else ()))
    if archives is not None:
        archives_root = Path(archives).resolve(strict=True)
        with open_directory(archives_root) as archives_fd:
            if not copy_from_fd(archives_fd, archive_candidates):
                raise ValueError(f"Missing GCS archive for {item['destination']} ({item['objectName']})")
        return _is_executable_payload(staged_archive, item, source_mode=source_mode)

    donor_names = (
        *((output_file, f'.{output_file}') if output_file else ()),
        f'.{safe_object}',
        f'.{leaf}',
    )
    with ExitStack() as stack:
        donor_fd = stack.enter_context(open_directory(donor_site))
        dest_parts = Path(item['destination']).parts
        try:
            dest_fd = open_directories(stack, donor_fd, dest_parts)
        except (FileNotFoundError, ValueError):
            dest_fd = None
        if dest_fd is not None and copy_from_fd(dest_fd, donor_names):
            return _is_executable_payload(staged_archive, item, source_mode=source_mode)
        try:
            cache_fd = open_directories(stack, donor_fd, ('.gcs-cache',))
        except (FileNotFoundError, ValueError):
            cache_fd = None
        if cache_fd is not None and copy_from_fd(cache_fd, (expected_sha,)):
            return _is_executable_payload(staged_archive, item, source_mode=source_mode)

    user_cache = Path.home() / '.cache/aegis-gcs'
    if user_cache.is_dir() and not user_cache.is_symlink():
        with open_directory(user_cache.resolve(strict=True)) as user_cache_fd:
            if copy_from_fd(user_cache_fd, (expected_sha, safe_object)):
                return _is_executable_payload(staged_archive, item, source_mode=source_mode)

    bucket = urllib.parse.quote(item['bucket'], safe='')
    obj_path = urllib.parse.quote(item['objectName'], safe='/')
    url = f'https://storage.googleapis.com/{bucket}/{obj_path}'
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != 'https' or parsed.netloc != 'storage.googleapis.com':
        raise ValueError(f'Disallowed GCS download URL: {url}')
    digest = hashlib.sha256()
    written = 0
    meta_exec = False
    opener = urllib.request.build_opener(_GcsHttpsRedirectHandler())
    # nosemgrep: python.lang.security.audit.dynamic-urllib-use-detected.dynamic-urllib-use-detected
    with opener.open(url, timeout=300) as response, staged_archive.open('wb') as dst_stream:  # nosec B310
        meta_exec = response.headers.get('x-goog-meta-executable') == '1'
        while chunk := response.read(1024 * 1024):
            written += len(chunk)
            if written > expected_size:
                raise ValueError(f"GCS archive download exceeded pinned size for {item['destination']}")
            require_free_space(job, reserve, incoming=len(chunk))
            dst_stream.write(chunk)
            digest.update(chunk)
    if written != expected_size:
        raise ValueError(f"GCS archive size mismatch for {item['destination']}")
    if digest.hexdigest() != expected_sha:
        raise ValueError(f"GCS archive SHA-256 mismatch for {item['destination']}")
    return _is_executable_payload(staged_archive, item, meta_executable=meta_exec)


def _validate_archive_links_in_memory(archive_links, object_name):
    for rel in archive_links:
        resolved = PurePosixPath()
        pending = list(reversed(rel.parts))
        followed = 0
        while pending:
            part = pending.pop()
            if part in ('', '.'):
                continue
            if part == '..':
                if not resolved.parts:
                    raise ValueError(f'GCS archive symlink escapes destination in {object_name}: {rel}')
                resolved = resolved.parent
            elif resolved / part in archive_links:
                target = PurePosixPath(archive_links[resolved / part])
                if target.is_absolute():
                    raise ValueError(f'GCS archive symlink escapes destination in {object_name}: {rel}')
                followed += 1
                if followed > 40:
                    raise ValueError(f'Too many GCS archive symlink hops in {object_name}: {rel}')
                pending.extend(reversed((resolved / part).parent.parts + target.parts))
                resolved = PurePosixPath()
            else:
                resolved = resolved / part


def _normalize_archive_member_path(raw_name, label):
    cleaned = re.sub(r'^(?:\./)+', '', raw_name)
    if raw_name.startswith('/') or not cleaned:
        raise ValueError(f'Unsafe GCS {label} entry: {raw_name}')
    rel = PurePosixPath(cleaned.rstrip('/'))
    if rel.is_absolute() or '..' in rel.parts or '.' in rel.parts or not rel.parts:
        raise ValueError(f'Unsafe GCS {label} entry: {raw_name}')
    return rel


def _ensure_private_subdirs(target_dir, rel_parent, archive_links, reserve):
    from android_cipd import staging_space

    cursor = target_dir
    built = PurePosixPath()
    for part in rel_parent.parts:
        built = built / part
        if built in archive_links:
            raise ValueError(f'GCS archive writes through an archive symlink: {built}')
        cursor = cursor / part
        if cursor.is_symlink():
            raise ValueError(f'GCS archive encountered an unexpected symlink directory: {cursor}')
        if not cursor.exists():
            staging_space(cursor.parent, reserve, entries=1)
            cursor.mkdir(mode=0o700)
        elif not cursor.is_dir():
            raise ValueError(f'GCS archive directory conflicts with a non-directory: {cursor}')


def _unlink_existing_non_dir(out_path):
    if os.path.lexists(out_path):
        if not out_path.is_symlink() and out_path.is_dir():
            raise ValueError(f'GCS archive file conflicts with an existing directory: {out_path}')
        out_path.unlink()


def _copy_stream_with_reserve(src_stream, dst_stream, *, job, reserve, require_free_space):
    while chunk := src_stream.read(1024 * 1024):
        require_free_space(job, reserve, incoming=len(chunk))
        dst_stream.write(chunk)


def _extract_verified_gcs_archive(
        archive_path, target_dir, object_name, *, reserve, job, output_file=None, executable=False):
    from android_cipd import require_free_space, staging_space

    target_dir.mkdir(parents=True, exist_ok=True)
    target_dir.chmod(0o700)
    output_file = _validate_gcs_output_file(output_file)
    archive_links = {}
    all_destinations = set()

    if zipfile.is_zipfile(archive_path):
        with zipfile.ZipFile(archive_path, 'r') as zf:
            regular_entries = []
            dir_entries = []
            for info in zf.infolist():
                if info.filename in ('.', './'):
                    continue
                rel = _normalize_archive_member_path(info.filename, 'zip')
                if info.is_dir():
                    dir_entries.append(rel)
                    continue
                if rel in all_destinations:
                    raise ValueError(f'Duplicate GCS zip entry: {info.filename}')
                all_destinations.add(rel)
                mode = (info.external_attr >> 16) & 0xFFFF
                if stat.S_ISLNK(mode):
                    archive_links[rel] = zf.read(info).decode('utf-8')
                else:
                    regular_entries.append((rel, info, mode))
            if any(parent in archive_links for path in (*dir_entries, *all_destinations) for parent in path.parents):
                raise ValueError(f'GCS zip archive writes through an archive symlink in {object_name}')
            _validate_archive_links_in_memory(archive_links, object_name)
            for rel in dir_entries:
                _ensure_private_subdirs(target_dir, rel, archive_links, reserve)
            for rel, info, mode in regular_entries:
                _ensure_private_subdirs(target_dir, rel.parent, archive_links, reserve)
                out_path = target_dir.joinpath(*rel.parts)
                _unlink_existing_non_dir(out_path)
                staging_space(out_path.parent, reserve, entries=1)
                if info.file_size > 0:
                    require_free_space(job, reserve, incoming=min(info.file_size, 1024 * 1024))
                with zf.open(info, 'r') as src_stream, out_path.open('xb') as dst_stream:
                    _copy_stream_with_reserve(
                        src_stream, dst_stream, job=job, reserve=reserve, require_free_space=require_free_space)
                out_path.chmod(0o700 if (mode & 0o100) else 0o600)
                require_free_space(job, reserve)
            for rel, link_target in archive_links.items():
                _ensure_private_subdirs(target_dir, rel.parent, archive_links, reserve)
                out_path = target_dir.joinpath(*rel.parts)
                _unlink_existing_non_dir(out_path)
                staging_space(out_path.parent, reserve, entries=1)
                out_path.symlink_to(link_target)
                if not out_path.resolve(strict=False).is_relative_to(target_dir):
                    out_path.unlink()
                    raise ValueError(f'GCS zip symlink escapes destination: {rel}')
        return

    if tarfile.is_tarfile(archive_path):
        with tarfile.open(archive_path, mode='r:*') as tf:
            members = [m for m in tf.getmembers() if m.name not in ('.', './')]
            extracted_regular = set()
            hardlinks = []
            dir_entries = []
            reg_entries = []
            for member in members:
                rel = _normalize_archive_member_path(member.name, 'tar')
                if member.isdir():
                    dir_entries.append(rel)
                    continue
                if rel in all_destinations:
                    raise ValueError(f'Duplicate GCS tar entry: {member.name}')
                all_destinations.add(rel)
                if member.issym():
                    archive_links[rel] = member.linkname
                elif member.islnk():
                    target_rel = _normalize_archive_member_path(member.linkname, 'tar hardlink')
                    hardlinks.append((rel, target_rel))
                elif member.isreg():
                    extracted_regular.add(rel)
                    reg_entries.append((rel, member))
                else:
                    raise ValueError(f'Unsupported GCS tar member type in {object_name}: {member.name}')
            if any(parent in archive_links for path in (*dir_entries, *all_destinations) for parent in path.parents):
                raise ValueError(f'GCS tar archive writes through an archive symlink in {object_name}')
            for rel, target_rel in hardlinks:
                if target_rel not in extracted_regular:
                    raise ValueError(f'Unsafe GCS tar hardlink target in {object_name}: {rel} -> {target_rel}')
            _validate_archive_links_in_memory(archive_links, object_name)
            for rel in dir_entries:
                _ensure_private_subdirs(target_dir, rel, archive_links, reserve)
            for rel, member in reg_entries:
                _ensure_private_subdirs(target_dir, rel.parent, archive_links, reserve)
                out_path = target_dir.joinpath(*rel.parts)
                _unlink_existing_non_dir(out_path)
                staging_space(out_path.parent, reserve, entries=1)
                if member.size > 0:
                    require_free_space(job, reserve, incoming=min(member.size, 1024 * 1024))
                extracted = tf.extractfile(member)
                if extracted is None:
                    raise ValueError(f'Unreadable GCS tar regular file: {member.name}')
                with extracted, out_path.open('xb') as dst_stream:
                    _copy_stream_with_reserve(
                        extracted, dst_stream, job=job, reserve=reserve, require_free_space=require_free_space)
                out_path.chmod(0o700 if (member.mode & 0o100) else 0o600)
                require_free_space(job, reserve)
            for rel, target_rel in hardlinks:
                _ensure_private_subdirs(target_dir, rel.parent, archive_links, reserve)
                out_path = target_dir.joinpath(*rel.parts)
                target_path = target_dir.joinpath(*target_rel.parts)
                _unlink_existing_non_dir(out_path)
                staging_space(out_path.parent, reserve, entries=1)
                os.link(target_path, out_path)
            for rel, link_target in archive_links.items():
                _ensure_private_subdirs(target_dir, rel.parent, archive_links, reserve)
                out_path = target_dir.joinpath(*rel.parts)
                _unlink_existing_non_dir(out_path)
                staging_space(out_path.parent, reserve, entries=1)
                out_path.symlink_to(link_target)
                if not out_path.resolve(strict=False).is_relative_to(target_dir):
                    out_path.unlink()
                    raise ValueError(f'GCS tar symlink escapes destination: {rel}')
        return

    if output_file is not None:
        out_path = target_dir / output_file
        _unlink_existing_non_dir(out_path)
        staging_space(target_dir, reserve, entries=1)
        with archive_path.open('rb') as src_stream, out_path.open('xb') as dst_stream:
            _copy_stream_with_reserve(
                src_stream, dst_stream, job=job, reserve=reserve, require_free_space=require_free_space)
        out_path.chmod(0o700 if executable else 0o600)
        require_free_space(job, reserve)
        return

    raise ValueError(f'Unsupported GCS archive format for {object_name}')


def verify_android_private_gcs(job, *, admission, browser=BROWSER, product_commit, profile, archives=None):
    """Authenticate and extract selected GCS archives into the private snapshot job."""
    ci_dir = str(Path(__file__).resolve().parent)
    if ci_dir not in sys.path:
        sys.path.insert(0, ci_dir)
    from android_cipd import private_member, require_free_space, staging_space
    from android_build_snapshot import (
        is_digest, payload_digest, read_private_context, receipt_admission_binding, receipt_digest,
        selected_gcs_destinations, source_identity, validate_gcs_receipt, validate_sync_admission,
    )

    job = Path(job).resolve(strict=True)
    if not is_digest(product_commit, 40) or admission.get('productCommit') != product_commit:
        raise ValueError('Private Android GCS verification differs from the product commit')
    if profile not in ('apk', 'internal', 'aab'):
        raise ValueError('Invalid private Android GCS build profile')
    origin = read_private_context(job)
    if origin.get('syncAdmission') != admission:
        raise ValueError('Private Android GCS verification differs from sealed origin admission')
    donor_site = Path(origin['site'])
    validate_sync_admission(donor_site, admission, product_commit, retained=True)
    destinations = selected_gcs_destinations(admission)
    minimum_free_gib = origin.get('minimumFreeGiB', 0)
    reserve = minimum_free_gib * 1024**3

    with tempfile.TemporaryDirectory(prefix='.gcs-staging-', dir=job) as staging_dir:
        staging_root = Path(staging_dir)
        for index, item in enumerate(admission['gcsObjects']):
            staged_archive = staging_root / f'archive-{index}'
            staging_space(staging_root, reserve, entries=1)
            is_executable = _stage_gcs_archive(
                item, donor_site, archives, staged_archive, reserve=reserve, job=job)
            require_free_space(job, reserve)
            dest_dir = private_member(job, Path(item['destination']), reserve=reserve)
            _extract_verified_gcs_archive(
                staged_archive, dest_dir, item['objectName'],
                reserve=reserve, job=job, output_file=item.get('outputFile'), executable=bool(is_executable))
            staged_archive.unlink(missing_ok=True)

    payloads = {destination: payload_digest(job, [destination]) for destination in sorted(destinations)}
    private_stat = (job / 'src').lstat()
    content = {
        **receipt_admission_binding(admission),
        **source_identity(job),
        'schemaVersion': 1,
        'profile': profile,
        'privateSourceDevice': private_stat.st_dev,
        'privateSourceInode': private_stat.st_ino,
        'objects': copy.deepcopy(admission['gcsObjects']),
        'payloads': payloads,
    }
    receipt = {**content, 'verifiedGcsSha256': receipt_digest(content)}
    validate_gcs_receipt(receipt, admission, profile, job)
    return receipt


def read_candidate_pin(name, browser=BROWSER, *, require_override=False):
    override = browser / 'ci-pins' / (name + '.json')
    if override.exists():
        pin = json.loads(override.read_text())
        patch_dir = (browser / pin['patchDirectory']).resolve()
        if not patch_dir.is_relative_to(browser.resolve()):
            raise ValueError('补丁目录必须位于 apps/browser 内')
    elif require_override:
        raise ValueError('缺少独立平台 pin：' + name)
    else:
        pin = {'version': (browser / 'CHROMIUM_VERSION').read_text().strip(),
               'commit': (browser / 'CHROMIUM_COMMIT').read_text().strip()}
        patch_dir = browser / 'patches'
    return pin, patch_dir


def read_committed_android_pin(browser, product_commit):
    pin = json.loads(git(browser, 'show', f'{product_commit}:./ci-pins/android.json', binary=True))
    patch_dir = Path(pin['patchDirectory'])
    if patch_dir.is_absolute() or patch_dir == Path('.') or '..' in patch_dir.parts:
        raise ValueError('Android 补丁目录必须位于 apps/browser 内')
    return pin


def committed_android_metadata(browser, product_commit):
    # 历史提交可能没有独立版本文件。不要借用当前工作区的版本。
    path = 'args/android-delivery-version.json'
    if not git(browser, 'ls-tree', '--name-only', product_commit, '--', path):
        return b'{}'
    return git(browser, 'show', f'{product_commit}:./{path}', binary=True)


@contextmanager
def committed_android_inputs(browser, product_commit):
    pin = read_committed_android_pin(browser, product_commit)
    root = Path(git(browser, 'rev-parse', '--show-toplevel')).resolve()
    tree = (browser.resolve().relative_to(root) / pin['patchDirectory']).as_posix()
    archive = git(root, 'archive', '--format=tar', f'{product_commit}:{tree}', binary=True)
    with tempfile.TemporaryDirectory(prefix='aegis-android-inputs-') as snapshot:
        with tarfile.open(fileobj=io.BytesIO(archive), mode='r:') as bundle:
            bundle.extractall(snapshot, filter='data')
        yield pin, Path(snapshot)


def candidate_pin(name, report, browser=BROWSER, *, inputs=None):
    pin, patch_dir = inputs if inputs is not None else read_candidate_pin(name, browser)
    if report.get('errors') or report.get('status') != 'checked':
        raise ValueError('官方核查不完整，禁止解释为无更新')
    official = report['candidates'][PLATFORMS[name][0]]
    if any(pin[k] != official[k] for k in ('version', 'commit')):
        raise ValueError(f"{name} 候选尚未适配官方 {official['version']}，不能拿 {pin['version']} 冒充升级")
    if not re.fullmatch('[0-9a-f]{40}', pin['commit']):
        raise ValueError('无效的 Chromium 提交')
    return pin, patch_dir


def validate_receipt(receipt, artifact_hash, run_id, android_dependencies=None):
    if android_dependencies is not None and receipt.get('androidDependenciesSha256') != android_dependencies:
        raise ValueError('Android acceptance receipt differs from the producer androidDependenciesSha256')
    if receipt.get('runId') != run_id or receipt.get('artifactSha256') != artifact_hash:
        raise ValueError('验收记录不是本次产物')
    checks = receipt.get('checks', {})
    if any(checks.get(key) != 'passed' for key in REQUIRED_CHECKS):
        raise ValueError('原生、浏览器运行、Actor 或漏洞回归尚未全部通过')
    if not isinstance(receipt.get('evidenceFiles'), list) or not receipt['evidenceFiles']:
        raise ValueError('验收记录缺少实际日志文件')


def collect_runtime_receipt(command, artifact, src, out, evidence, minimum, result, baseline, features, *,
                            site_fd=None, supervisor=None, android_config=None):
    """保留每次真实验收的原始收据和日志，仅向顶层汇总已核验的相对路径。"""
    if not isinstance(command, list) or not command or not all(isinstance(x, str) for x in command):
        raise ValueError('候选包已生成，但未配置真实运行验收命令，不能标记通过')
    command = command_argv(command, allow_path_lookup=False)
    evidence = evidence.resolve()
    acceptance_env = check_lab_adb(android_config, evidence) if android_config is not None else None
    attempt = Path(tempfile.mkdtemp(prefix='acceptance-', dir=evidence))
    runtime = attempt / 'runtime'
    runtime.mkdir()
    previous = evidence / 'acceptance.json'
    if previous.exists():
        previous.replace(attempt / 'previous-acceptance.json')
    receipt = runtime / 'acceptance.json'
    baseline_path = evidence / 'feature-baseline.json'
    run([*command, '--artifact', artifact, '--source', src, '--out', out, '--evidence', runtime,
         '--receipt', receipt, '--run-id', result['runId'], '--baseline', baseline_path],
        src, attempt / 'acceptance.log', src, minimum, allow_path_lookup=False,
        site_fd=site_fd, supervisor=supervisor, env=acceptance_env)
    if runtime.resolve() != runtime or receipt.is_symlink() or not receipt.is_file():
        raise ValueError('本次平台验收未生成收据')
    if json.loads(baseline_path.read_bytes()) != baseline:
        raise ValueError('验收期间功能基线发生变化')
    raw_receipt = receipt.read_bytes()
    accepted = json.loads(raw_receipt)
    validate_receipt(accepted, result['artifactSha256'], result['runId'], baseline.get('androidDependenciesSha256'))
    for key in ('productCommit', 'productVersion', 'sourceTree', 'v8Tree'):
        if accepted.get(key) != baseline[key]:
            raise ValueError('验收记录的源码或产品基线不一致：' + key)
    verify_uploadable_evidence(accepted, evidence, runtime=runtime)
    contract.validate_features(accepted, features, baseline['featureContractSha256'], baseline['platform'], runtime)

    runtime_relative = runtime.relative_to(evidence)

    def evidence_file(relative):
        if (runtime / relative).samefile(receipt):
            raise ValueError('验收收据不能作为本次验收日志')
        return (runtime_relative / relative).as_posix()

    accepted['evidenceFiles'] = [evidence_file(item) for item in accepted['evidenceFiles']]
    for check in accepted['featureChecks'].values():
        if 'file' in check:
            check['file'] = evidence_file(check['file'])
    result['runtimeReceipt'] = {'file': receipt.relative_to(evidence).as_posix(),
                                'sha256': hashlib.sha256(raw_receipt).hexdigest()}
    return accepted


def build_targets(name, features):
    targets = (['chrome_public_apk', 'aegis_agent_core_unittests'] if name == 'android' else
               ['chrome', 'aegis_agent_core_unittests', 'aegis_github_update_unittests'])
    if name == 'windows':
        targets.append('mini_installer')
    if name in ('mac', 'windows'):
        targets.extend(['aegis_torrent_unittests', 'aegis_browser_unittests'])
    for feature in features:
        if RELEASE_PLATFORM[name] in feature['platforms']:
            targets.extend(feature.get('nativeTargets', []))
    return list(dict.fromkeys(targets))


def checked_cases(summary, filters, suite):
    """按测试程序列出的用例核对实际执行，任何遗漏、跳过或重试都保留为失败。"""
    def selected(name):
        return any(fnmatch.fnmatchcase(name, pattern) for pattern in filters)
    if set(summary.get('global_tags', [])) & {
            'EARLY_SUMMARY', 'CAUGHT_TERMINATION_SIGNAL', 'BROKEN_TEST_EARLY_EXIT'}:
        raise ValueError(suite + '测试摘要不完整')
    expected = {name for name in summary['all_tests'] if selected(name)}
    iterations = summary['per_iteration_data']
    if not expected or len(iterations) != 1 or {n for n in iterations[0] if selected(n)} != expected:
        raise ValueError(suite + '测试清单为空或实际执行不完整')
    for name in expected:
        attempts = iterations[0][name]
        if (not isinstance(attempts, list) or len(attempts) != 1 or not isinstance(attempts[0], dict)
                or attempts[0].get('status') != 'SUCCESS'):
            raise ValueError(suite + '用例失败、跳过或发生重试：' + name)
        # GTEST_SKIP() 可仅在 result_parts 中标记 skip，顶层仍是 SUCCESS。
        parts = attempts[0].get('result_parts', [])
        if not isinstance(parts, list) or any(
                not isinstance(part, dict) or part.get('type') != 'success' for part in parts):
            raise ValueError(suite + '用例失败、跳过或发生重试：' + name)
    return expected


def gesture_cases(summary, filters):
    return checked_cases(summary, filters, '手势')


def torrent_cases(summary):
    cases = checked_cases(summary, ['*'], 'BT')
    if ('AegisTorrentTransferTest.DownloadsIdenticalPayloadFromTwoLocalSeeds' not in cases or
            not any(case.startswith('AegisTorrentSafetyTest.') for case in cases)):
        raise ValueError('BT 缺少安全测试或本机双节点传输测试')
    return sorted(cases)


def mac_access_inputs(config, src, evidence):
    """仅接受构建机显式配置的测试输入，不从产品目录或上传目录取值。"""
    value = config.get('macAccessTestDir')
    if not isinstance(value, str) or not Path(value).is_absolute():
        raise ValueError('Mac 候选需要 macAccessTestDir 绝对路径')
    directory = Path(value).resolve()
    # macOS 常用卷不区分大小写，配置阶段输出目录可能还未创建。
    def canonical(path):
        return Path(str(path.resolve()).casefold())

    dev, upload = canonical(src / MAC_ACCESS_OUT), canonical(evidence)
    if dev.is_relative_to(upload) or upload.is_relative_to(dev):
        raise ValueError('Mac 代理私有测试输出与上传目录不能重叠')
    if any(canonical(directory).is_relative_to(canonical(root)) for root in (src, ROOT, evidence)):
        raise ValueError('macAccessTestDir 必须独立于源码、产物和上传目录')
    check_mac_input_files(directory)
    return directory


def check_mac_input_files(directory):
    for filename in MAC_ACCESS_FILES:
        path = directory / filename
        if path.is_symlink() or not path.is_file() or not os.access(path, os.R_OK) or not path.stat().st_size:
            raise ValueError('macAccessTestDir 缺少有效的 ' + filename)


def mac_input_hashes(directory):
    check_mac_input_files(directory)
    return {filename: sha256(directory / filename) for filename in MAC_ACCESS_FILES}


def build_mac_coordinator(src, gn, ninja, jobs, evidence, minimum):
    # 在同一源码锁内使用独立的 DEV 测试输出。正式包不能启用本地节点或读取 DEV 文件。
    dev = src / MAC_ACCESS_OUT
    if dev.resolve() != dev or (dev / '.aegis/build.lock').exists() or (dev / 'args.gn').is_symlink():
        raise ValueError('Mac 代理测试输出目录被重定向或正在使用')
    args = (BROWSER / 'args/aegis.gn').read_text(encoding='utf-8')
    args += '\naegis_access_product_channel = "debug"\nuse_siso = false\nv8_enable_memory_corruption_api = false\n'
    run([gn, 'gen', dev, '--args=' + args, '--check'], src, evidence / 'access-gn.log', src, minimum)
    run([ninja, '-C', dev, '-j', str(jobs), MAC_COORDINATOR], src, evidence / 'access-build.log', src, minimum)


def run_mac_coordinator(src, inputs, flags, path, filters, suite, minimum):
    if inputs is None:
        raise ValueError('缺少 Mac 代理原生测试输入，禁止回退到正式构建')
    dev = src / MAC_ACCESS_OUT
    binary = dev / MAC_COORDINATOR
    if binary.resolve() != binary:
        raise ValueError('Mac 代理测试程序不能重定向')
    binary_hash = sha256(binary)
    args_hash = sha256(dev / 'args.gn')
    # 日志、原始摘要可能带本机配置和命令行。只上传校验过的用例、状态和摘要哈希。
    private = Path(tempfile.mkdtemp(prefix='receipt-', dir=dev))
    raw = private / 'summary.json'
    # 核心启动时会重新读取配置。每次执行只使用本次的私有快照。
    hashes = mac_input_hashes(inputs)
    binding = private / 'inputs.json'
    with tempfile.TemporaryDirectory(dir=private) as tmp:
        snapshot = Path(tmp)
        for filename in MAC_ACCESS_FILES:
            target = snapshot / filename
            shutil.copyfile(inputs / filename, target)
            target.chmod(0o400)
        if mac_input_hashes(snapshot) != hashes:
            raise ValueError('准备 Mac 代理测试时输入发生变化')
        run([binary, *flags, '--aegis-access-dev-core-manifest=' + str(snapshot / 'core-manifest.json'),
             '--aegis-access-dev-node-config=' + str(snapshot / 'node.json'),
             '--test-launcher-summary-output=' + str(raw)], src, private / 'coordinator.log', src, minimum)
        if mac_input_hashes(snapshot) != hashes or mac_input_hashes(inputs) != hashes:
            raise ValueError('验收期间 Mac 代理测试输入发生变化')
    if sha256(binary) != binary_hash or sha256(dev / 'args.gn') != args_hash:
        raise ValueError('验收期间 Mac 代理测试程序或构建参数发生变化')
    summary = json.loads(raw.read_text(encoding='utf-8'))
    cases = checked_cases(summary, filters, suite)
    write_json(binding, {'nonce': os.urandom(16).hex(), 'sha256': hashes})
    results = {}
    for name in sorted(cases):
        attempt = summary['per_iteration_data'][0][name][0]
        results[name] = [{'status': attempt['status'], 'result_parts': [
            {'type': part['type']} for part in attempt.get('result_parts', [])]}]
    write_json(path, {'all_tests': sorted(cases), 'per_iteration_data': [results],
                      'build': MAC_ACCESS_OUT, 'binarySha256': binary_hash,
                      'argsSha256': args_hash, 'rawSummarySha256': sha256(raw),
                      'privateReceiptSha256': sha256(binding)})
    return cases


def run_filtered_tests(feature, name, src, out, evidence, minimum, *, prefix, suite, mac_inputs=None):
    filters = (feature['testFilters'] if 'testFilters' in feature
               else feature['testFiltersByPlatform'][RELEASE_PLATFORM[name]])
    directory = Path(tempfile.mkdtemp(prefix=prefix, dir=evidence))
    cases = set()
    summaries = {}
    flags = ['--gtest_filter=' + ':'.join(filters), '--no-proxy-server',
             '--test-launcher-jobs=1', '--test-launcher-retry-limit=0',
             '--test-launcher-test-part-results-limit=-1',
             '--test-launcher-total-shards=1', '--test-launcher-shard-index=0']
    for target in feature['nativeTargets']:
        path = directory / (target + '.json')
        if name == 'mac' and target == MAC_COORDINATOR:
            cases.update(run_mac_coordinator(src, mac_inputs, flags, path, filters, suite, minimum))
        else:
            binary = out / (target + ('.exe' if name == 'windows' else ''))
            run([binary, *flags, '--test-launcher-summary-output=' + str(path)],
                src, directory / (target + '.log'), out, minimum)
            cases.update(checked_cases(json.loads(path.read_text(encoding='utf-8')), filters, suite))
        summaries[target] = {'file': path.relative_to(evidence).as_posix(), 'sha256': sha256(path)}
    if any(not any(fnmatch.fnmatchcase(n, pattern) for n in cases) for pattern in filters):
        raise ValueError(suite + '功能清单中的测试过滤器未命中')
    return {'executed': len(cases), 'cases': sorted(cases), 'summaries': summaries}


def run_desktop_entry_tests(features, name, src, out, evidence, minimum, *, mac_inputs=None):
    by_id = {f['id']: f for f in features if RELEASE_PLATFORM[name] in f['platforms']}
    required = ['desktop-page-translation']
    if name == 'mac':
        required.extend(['p01-two-hop-tls', 'mac-access-site-proxy-session'])
    elif name == 'windows':
        required.extend(['kAegisLegacyTaskPanel', 'windows-installer-progress'])
    return {
        key: run_filtered_tests(by_id[key], name, src, out, evidence, minimum,
                                prefix=key + '-', suite=by_id[key]['name'], mac_inputs=mac_inputs)
        for key in required
    }


def run_workspace_tests(feature, name, src, out, evidence, minimum):
    # 工作区共用浏览器工具开关，参数化原生用例只在桌面端编译。
    selection = {'nativeTargets': ['aegis_browser_unittests'],
                 'testFilters': feature['testFiltersByPlatform'][RELEASE_PLATFORM[name]]}
    return run_filtered_tests(selection, name, src, out, evidence, minimum,
                              prefix='workspace-', suite='本地工作区')


def run_gesture_tests(feature, name, src, out, evidence, minimum):
    report = run_filtered_tests(feature, name, src, out, evidence, minimum, prefix='gestures-', suite='手势')
    cases = set(report['cases'])
    pdf = {n for n in cases if fnmatch.fnmatchcase(n, '*AegisGesturePdfTest.*')}
    for prefix in {n.rpartition('/')[0] for n in pdf}:
        if not {prefix + '/0', prefix + '/1'} <= pdf:
            raise ValueError('PDF 手势缺少 GuestView 或 OOPIF 模式')
    if not pdf:
        raise ValueError('缺少 PDF 手势用例')
    return report


def verify_candidate_upload_tree(workspace, evidence):
    """Check every entry before Actions can follow a link while collecting diagnostics."""
    if evidence.parent != Path('ci-evidence'):
        raise ValueError('Expected a candidate directory immediately below ci-evidence')
    root = workspace.resolve(strict=True) / evidence
    if root.resolve(strict=True) != root or not root.is_dir():
        raise ValueError('Candidate evidence directory was redirected')
    pending = [root]
    while pending:
        directory = pending.pop()
        for entry in directory.iterdir():
            info = entry.lstat()
            if getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise ValueError(f'Cannot upload a linked candidate entry: {entry}')
            if stat.S_ISDIR(info.st_mode):
                pending.append(entry)
            elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError(f'Cannot upload a linked or special candidate entry: {entry}')


def verify_uploadable_evidence(receipt, evidence, *, runtime=None):
    """验收日志相对于本次运行目录，工作流保留文件位于证据根目录。"""
    root = evidence.resolve()
    directory = root if runtime is None else runtime.resolve()
    if not directory.is_relative_to(root):
        raise ValueError('本次运行目录超出候选证据目录')
    references = list(receipt['evidenceFiles'])
    references.extend(check['file'] for check in receipt.get('featureChecks', {}).values() if 'file' in check)
    for item in references:
        if not isinstance(item, str) or not item:
            raise ValueError('候选上传要求可见的相对验收日志路径')
        path = Path(item)
        if path.anchor or PureWindowsPath(item).anchor or any(part.startswith('.') for part in path.parts):
            raise ValueError('候选上传要求可见的相对验收日志路径：' + item)
        absolute = directory / path
        if absolute.parent == root and path.name.casefold() in {'result.json', 'summary.md'}:
            raise ValueError('候选验收日志不能占用工作流保留路径：' + item)
        resolved = absolute.resolve()
        if (not resolved.is_relative_to(directory) or resolved != absolute
                or not absolute.is_file() or not absolute.stat().st_size):
            raise ValueError('验收日志缺失或超出本次证据目录：' + item)


def verify_accepted_artifact(artifact, expected_sha):
    if artifact.is_symlink() or not artifact.is_file() or sha256(artifact) != expected_sha:
        raise ValueError('候选产物在验收期间发生变化：' + str(artifact))


def command_argv(command, *, allow_path_lookup=True):
    if not isinstance(command, (list, tuple)) or not command:
        raise ValueError('命令参数必须是非空数组')
    if not all(isinstance(item, (str, os.PathLike)) for item in command):
        raise ValueError('命令参数必须是路径或字符串')
    executable = Path(command[0])
    if executable.is_absolute():
        resolved = executable.resolve(strict=True)
    elif allow_path_lookup:
        resolved = Path(system_tool(str(executable)))
    else:
        raise ValueError('验收命令必须使用绝对可执行文件路径')
    if not resolved.is_file() or not os.access(resolved, os.X_OK):
        raise ValueError('命令首项不是可执行文件：' + str(resolved))
    return [str(resolved), *(str(item) for item in command[1:])]


def windows_system_executable(name):
    system_root = os.environ.get('SystemRoot')
    if not system_root:
        raise RuntimeError('Windows 缺少 SystemRoot，无法安全定位系统工具')
    executable = (Path(system_root) / 'System32' / name).resolve(strict=True)
    if not executable.is_file():
        raise RuntimeError('Windows 系统工具不存在：' + str(executable))
    return str(executable)


@contextmanager
def supervised_linux_command(argv, cwd, stdout, stderr, supervisor, env=None, *, pass_fds=()):
    """Drain the native supervisor before the caller can release the checkout lock."""
    process = None
    interrupted = None
    signals = tuple(sig for name in ('SIGINT', 'SIGTERM', 'SIGHUP') if (sig := getattr(signal, name, None)) is not None)

    def cancel(signum, _frame):
        nonlocal interrupted
        if interrupted is None:
            interrupted = signum
            if process is not None:
                process.terminate()

    previous = {sig: signal.signal(sig, cancel) for sig in signals}
    try:
        popen_kwargs = {}
        if env is not None:
            popen_kwargs['env'] = env
        if pass_fds:
            popen_kwargs['pass_fds'] = pass_fds
        # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit.dangerous-subprocess-use-audit
        process = subprocess.Popen([sys.executable, '-B', '-c', supervisor, *argv], cwd=cwd,  # nosec B603
                                   stdout=stdout, stderr=stderr, start_new_session=True, shell=False,
                                   **popen_kwargs)
        if isinstance(getattr(process, 'pid', None), int):
            process._aegis_supervised = True
        if interrupted is not None:
            process.terminate()
        yield process
    finally:
        try:
            if (process is not None and getattr(process, '_aegis_reaped', False) is not True
                    and process.poll() is None):
                process.terminate()
                process.wait()
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)
    if interrupted is not None:
        raise InterruptedError(f'Candidate command interrupted by signal {interrupted}')


def stop_candidate_process(process):
    if os.name == 'nt':
        subprocess.run([windows_system_executable('taskkill.exe'), '/PID', str(process.pid), '/T', '/F'], check=False)
    elif getattr(process, '_aegis_supervised', False) is True:
        process.terminate()
    else:
        stop_tree = runpy.run_path(str(BROWSER / 'scripts/build_processes.py'))['stop_process_tree']
        try:
            stop_tree(process.pid)
        except ProcessLookupError:
            pass


def _execute_monitored_command(command, cwd, log, disk_path, minimum, *, allow_path_lookup=True, site_fd=None,
                               stdout_path=None, env=None, supervisor=None):
    argv = command_argv(command, allow_path_lookup=allow_path_lookup)
    log.parent.mkdir(parents=True, exist_ok=True)
    if log.is_symlink():
        log.unlink()
    with ExitStack() as files:
        stream = files.enter_context(log.open('w', encoding='utf-8'))
        stdout = stream if stdout_path is None else files.enter_context(tempfile.TemporaryFile())
        stderr = subprocess.STDOUT if stdout_path is None else stream
        volumes = [disk_path]
        if disk_path.stat().st_dev != os.fstat(stream.fileno()).st_dev:
            volumes.append(log.parent if os.name == 'nt' else stream.fileno())
        options = {'creationflags': subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == 'nt' else {'start_new_session': True}
        if site_fd is not None:
            base_env = os.environ if env is None else env
            options.update(pass_fds=(site_fd,), env={**base_env, 'AEGIS_CHROMIUM_SITE_LOCK_FD': str(site_fd),
                                                     'AEGIS_CHROMIUM_SITE_LOCK_MODE': 'exclusive',
                                                     'PYTHONDONTWRITEBYTECODE': '1',
                                                     'CHROMIUM_BUILDTOOLS_PATH': str(Path(cwd) / 'buildtools')})
        elif env is not None:
            options['env'] = env
        if sys.platform == 'linux':
            if supervisor is None:
                supervisor = _git_blob(ROOT, 'HEAD:apps/browser/scripts/build_processes.py',
                                       BROWSER / 'scripts/build_processes.py').decode('utf-8')
            process = files.enter_context(
                supervised_linux_command(argv, cwd, stdout, stderr, supervisor,
                                         env=options.get('env'), pass_fds=options.get('pass_fds', ())))
        else:
            process = subprocess.Popen(argv, cwd=cwd, stdout=stdout, stderr=stderr, shell=False, **options)
        try:
            started = time.monotonic()
            while process.poll() is None:
                if (any(shutil.disk_usage(volume).free < minimum * 1024**3 for volume in volumes)
                        or time.monotonic() - started > 23 * 3600):
                    raise RuntimeError('空间不足或执行超时，已停止并保留全部文件')
                time.sleep(2)
            process._aegis_reaped = True
        except BaseException:
            stop_candidate_process(process)
            process.wait()
            process._aegis_reaped = True
            raise
        if stdout_path is not None:
            stdout.seek(0)
            replace_file(stdout_path, stdout.read())
        if process.returncode:
            raise RuntimeError(f'命令退出 {process.returncode}，见 {log.name}')


def run(command, cwd, log, disk_path, minimum, *, allow_path_lookup=True, site_fd=None, stdout_path=None, env=None,
        supervisor=None):
    _execute_monitored_command(command, cwd, log, disk_path, minimum, allow_path_lookup=allow_path_lookup,
                               site_fd=site_fd, stdout_path=stdout_path, env=env, supervisor=supervisor)


def check_lab_adb(config, evidence):
    if 'androidAdb' in config and config['androidAdb'] is None:
        return None
    spec_str = os.environ.get('ADB_SERVER_SOCKET')
    if not spec_str:
        host = os.environ.get('ANDROID_ADB_SERVER_ADDRESS') or 'localhost'
        port = os.environ.get('ANDROID_ADB_SERVER_PORT') or '5037'
        spec_str = f'tcp:{host}:{port}'
    kind, _, address = spec_str.partition(':')
    try:
        if kind == 'tcp':
            host, separator, port = address.rpartition(':')
            if not separator:
                host = ''
            if not port.isascii() or not port.isdecimal() or not 0 < int(port) <= 65535:
                raise ValueError('Invalid lab ADB TCP port')
            connection = socket.create_connection((host.strip('[]') or 'localhost', int(port)), timeout=5)
        elif kind in ('localfilesystem', 'localabstract') and address:
            connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        else:
            raise ValueError('Unsupported lab ADB server socket')
        with connection:
            connection.settimeout(5)
            if kind != 'tcp':
                connection.connect(address if kind == 'localfilesystem' else '\0' + address)
            connection.sendall(b'000chost:version')
            with connection.makefile('rb') as stream:
                reply = stream.read(12)
            if not re.fullmatch(rb'OKAY0004[0-9a-fA-F]{4}', reply):
                raise ValueError('Invalid host:version reply from the lab ADB service')
    except OSError as error:
        raise RuntimeError(f'Cannot connect to the lab-managed ADB service: {error}') from error
    executable = config.get('androidAdb')
    if executable is None:
        sdk = os.environ.get('ANDROID_SDK_ROOT') or os.environ.get('ANDROID_HOME')
        sdk_adb = Path(sdk) / 'platform-tools/adb' if sdk else None
        executable = str(sdk_adb) if sdk_adb and sdk_adb.is_file() else shutil.which('adb')
    if not executable:
        raise ValueError('Lab ADB client missing; configure androidAdb with its absolute path')
    if config.get('androidAdb') and not Path(executable).is_absolute():
        raise ValueError('androidAdb must be an absolute executable path')
    argv = command_argv([Path(executable).absolute(), 'version'], allow_path_lookup=False)
    version = subprocess.check_output(argv, text=True, timeout=5)
    match = re.search(r'^Android Debug Bridge version 1\.0\.(\d+)$', version, re.MULTILINE)
    if not match or int(match[1]) != int(reply[8:], 16):
        raise ValueError('Lab ADB client/server protocol mismatch; ask the lab to align versions')
    verified = argv[0]
    (evidence / 'adb-preflight.log').write_text(f'host:version {reply[8:].decode("ascii")}\n', encoding='utf-8')
    return {**os.environ, 'ADB_SERVER_SOCKET': spec_str, 'AEGIS_ANDROID_ADB': verified,
            'PATH': str(Path(verified).parent) + os.pathsep + os.environ.get('PATH', '')}


def require_android_candidate_paths(out):
    for path in (out.parent, out, out / 'args.gn', out / 'build.ninja',
                 out / '.aegis-ci', out / '.aegis-ci/build-number.json', out / 'apks',
                 out / 'apks/ChromePublic.apk', out / 'apks/ChromePublic.apk.idsig'):
        if path.is_symlink():
            raise ValueError(f'Android candidate output must not use symlinks: {path}')


def require_android_v8_checkout(src):
    v8 = src / 'v8'
    if not v8.is_dir() or v8.is_symlink() or v8.resolve() != v8:
        raise ValueError(f'Android requires a real, independent V8 checkout: {v8}')
    if Path(git(v8, 'rev-parse', '--show-toplevel')).resolve() != v8:
        raise ValueError(f'Android requires a real, independent V8 checkout: {v8}')


def checkout_matches(checkout, commit, tree):
    if _git_supports_binary():
        return git(checkout, 'rev-parse', 'HEAD', 'HEAD^{tree}').splitlines() == [commit, tree]
    return git(checkout, 'rev-parse', 'HEAD') == commit and git(checkout, 'rev-parse', 'HEAD^{tree}') == tree


def archive_android_candidate_outputs(out, tracking):
    if not out.exists():
        return None
    previous_outputs = [path for path in out.iterdir() if path != tracking]
    if not previous_outputs:
        return None
    tracking.mkdir(parents=True, exist_ok=True)
    retained = sorted(tracking.glob('previous-build-*'))
    if retained:
        raise ValueError(f'Move the retained Android candidate build archive before rebuilding: {retained[0]}')
    archive = Path(tempfile.mkdtemp(dir=tracking, prefix='previous-build-'))
    for path in previous_outputs:
        path.replace(archive / path.name)
    return archive


def mac_product_version(src, browser, previous=0):
    header = contract.sparkle.PRODUCT_HEADER
    current = (src / header).read_text(encoding='utf-8')
    if current != (browser / "overlay" / header).read_text(encoding='utf-8'):
        raise ValueError("源码与产品 Mac 版本头不一致")
    version, number = contract.desktop_version(browser, current)
    contract.require_forward(version, number, previous, macos=True)
    return version, number


def build_version_floor(name, cached):
    number = cached.get('number', 0)
    if name == 'android':
        return number
    # 旧 Windows 计数器没有系列时，仍按原来的构建号下限核对。
    return cached.get('version', number if name == 'windows' else 0)


def check_mac_install_history(identity, cached, info):
    sparkle = contract.sparkle
    product, recorded = identity
    previous = cached.get('version')
    floor = (sparkle.install_serial(previous, cached.get('macInstallSerial')) if previous
             else cached.get('number', 0))
    built = info.get('AegisProductVersion')
    if built is not None:
        contract.require_forward(product, sparkle.product_parts(product)[-1], built, macos=True)
        built_bundle = sparkle.app_bundle_version(info)
        if info.get('CFBundleShortVersionString') == sparkle.short_version(built) and info.get('CFBundleVersion') != built_bundle:
            raise ValueError('现有 App 的 Mac 安装序号与 plist 不一致')
        floor = max(floor, sparkle.bundle_serial(built_bundle))
    serial = sparkle.install_serial(product, recorded)
    if serial <= floor:
        raise ValueError('本次 Mac 安装序号必须高于缓存和现有 App')
    return serial


def read_build_config(mac_upstream=False, *, android=False):
    config_path = os.environ.get('AEGIS_CI_CONFIG')
    if not config_path:
        raise ValueError('缺少构建机环境 AEGIS_CI_CONFIG，参见接入文档')
    if android:
        ci_dir = str(Path(__file__).resolve().parent)
        if ci_dir not in sys.path:
            sys.path.insert(0, ci_dir)
        from android_cipd import read_android_site_config

        return read_android_site_config(config_path, candidate=True, include_config=True)
    config = json.loads(Path(config_path).read_text(encoding='utf-8'))
    if mac_upstream:
        root = os.environ.get('CHROMIUM_ROOT')
        if not root or Path(config['sourceRoot']).resolve() != (Path(root) / 'src').resolve():
            raise ValueError('Mac 验收配置的源码路径与本次上游准备目录不一致')
        command_argv(config.get('acceptanceCommand'), allow_path_lookup=False)
    return config


def android_candidate_site(source):
    configured = os.environ.get('CHROMIUM_ROOT')
    if configured:
        return Path(configured).resolve(strict=True)
    site = runpy.run_path(str(BROWSER / 'scripts/ci/android_cipd.py'))
    site['require_unmounted_source'](source)
    return source.parent


@contextmanager
def candidate_checkout(lock, android, *, source=None, expected_identity=None):
    signals = tuple(sig for name in ('SIGHUP', 'SIGINT', 'SIGTERM')
                    if os.name == 'posix' and (sig := getattr(signal, name, None)) is not None)
    pending = None
    active = False
    owned = False

    def cancel(signum, _frame):
        nonlocal pending
        pending = signum
        if active:
            raise InterruptedError(f'Candidate checkout verification interrupted by signal {signum}')

    previous = {sig: signal.signal(sig, cancel) for sig in signals}
    try:
        lease = nullcontext()
        site = runpy.run_path(str(BROWSER / 'scripts/ci/android_cipd.py'))
        if android:
            if expected_identity is not None and not os.path.lexists(lock.parent / '.aegis-cipd.lock'):
                descriptor = site['open_legacy_android_site_lock'](lock.parent, source,
                                                                  expected_identity=expected_identity, exclusive=True)
                os.close(descriptor)
            lease = site['chromium_site_lock'](lock.parent, exclusive=True, inspect_git=False,
                                                create=expected_identity is None)
        with lease as site_fd:
            if android:
                site['require_unreserved_checkout'](lock.parent)
                if source is not None:
                    site['registered_source_identity'](source, lock.parent)
                    verify_repository_indexes(lock.parent / 'src', android=True)
                coordination = site['site_coordination'](lock.parent)
                if os.name == 'posix' and coordination == lock.parent and lock.parent.stat().st_uid != os.geteuid():
                    raise ValueError('Have the CI administrator provision the shared site coordination directory')
            lock = site['candidate_lock_path'](lock.parent, android=android)
            lock.mkdir()
            owned = True
            active = True
            if pending is not None:
                raise InterruptedError(f'Candidate checkout acquisition interrupted by signal {pending}')
            try:
                yield site_fd
            finally:
                active = False
                if owned:
                    lock.rmdir()
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def build(name, evidence, *, mac_upstream=False):
    evidence.mkdir(parents=True, exist_ok=True)
    run_id = f"{os.environ.get('GITHUB_RUN_ID', 'local')}-{os.environ.get('GITHUB_RUN_ATTEMPT', '1')}"
    result = {'platform': name, 'runId': run_id, 'startedAt': now(), 'status': 'preflight',
              'productCommit': os.environ.get('GITHUB_SHA'), 'releaseReady': False, 'installed': False, 'runtimeAcceptance': 'pending'}
    state = evidence / 'result.json'
    write_json(state, result)
    previous_umask = None
    try:
        if mac_upstream and name != 'mac':
            raise ValueError('独立 Mac 验收只接受 mac 平台')
        if not os.environ.get('AEGIS_CI_CONFIG'):
            raise ValueError('缺少构建机环境 AEGIS_CI_CONFIG，参见接入文档')
        if product_status(ROOT):
            raise ValueError('产品仓库存在未提交改动，不能绑定发行基线')
        product_commit = git(ROOT, 'rev-parse', 'HEAD')
        if os.environ.get('GITHUB_SHA', product_commit) != product_commit:
            raise ValueError('运行提交与产品仓库不一致')
        features, feature_hash = contract.load(BROWSER, enforce_history=True)
        if name == 'android' and _git_supports_binary():
            committed_contract = git(BROWSER, 'show', f'{product_commit}:./release-feature-contract.json', binary=True)
            if feature_hash != hashlib.sha256(committed_contract).hexdigest():
                raise ValueError('Android release feature contract differs from the producer commit')
        result.update(productCommit=product_commit, featureContractSha256=feature_hash)
        _, host, arch, args_name, out_name = PLATFORMS[name]
        host_arch = platform.machine().lower()
        if name == 'android':
            expected_arch = os.environ.get('AEGIS_ANDROID_CANDIDATE_HOST_ARCH')
            aliases = {'amd64': 'x86_64', 'x64': 'x86_64', 'arm64': 'aarch64'}
            canonical_arch = aliases.get(host_arch, host_arch)
            runner_arch = os.environ.get('RUNNER_ARCH', '')
            result.update(hostArchitecture=host_arch, runnerName=os.environ.get('RUNNER_NAME'),
                          runnerArchitecture=runner_arch, expectedHostArchitecture=expected_arch,
                          androidToolchainAttestation='pending', nativeRunnerCutoverReady=False)
            if expected_arch and canonical_arch != expected_arch:
                raise ValueError(f'Android candidate host architecture is {host_arch}, expected {expected_arch}')
            if expected_arch and (runner_arch or os.environ.get('GITHUB_ACTIONS') == 'true'):
                if aliases.get(runner_arch.lower(), runner_arch.lower()) != expected_arch:
                    raise ValueError(f'Android candidate runner architecture is {runner_arch or "unknown"}, expected {expected_arch}')
        if platform.system() != host or host_arch not in arch:
            raise ValueError(f'{name} 构建机系统或架构不匹配')
        expected_identity = None
        if name == 'android':
            config, expected_identity = read_build_config(android=True)
        else:
            config = read_build_config(mac_upstream)
        if name == 'android':
            previous_umask = os.umask(0o022)
            os.umask(previous_umask | 0o022)
        src = Path(config['sourceRoot']).resolve(strict=True)
        mac_inputs = mac_access_inputs(config, src, evidence) if name == 'mac' else None
        site = android_candidate_site(src) if name == 'android' else src.parent
        if not (src / 'BUILD.gn').is_file() or not (site / '.gclient').is_file():
            raise ValueError('需要独立、已同步依赖的 Chromium 候选源码')
        report = json.loads((evidence / ('mac/latest.json' if mac_upstream else 'upstream/latest.json')).read_text(encoding='utf-8'))
        minimum = max(30, int(config.get('minFreeGiB', 100)))
        lock = site / '.aegis-ci-lock'
        ci_dir = str(Path(__file__).resolve().parent)
        if ci_dir not in sys.path:
            sys.path.insert(0, ci_dir)
        supervisor = None
        if name == 'android':
            supervisor = _git_blob(ROOT, f'{product_commit}:apps/browser/scripts/build_processes.py',
                                   BROWSER / 'scripts/build_processes.py').decode('utf-8')
        inputs_ctx = (committed_android_inputs(BROWSER, product_commit)
                      if (name == 'android' and _git_supports_binary() and (ROOT / '.git').exists())
                      else nullcontext())
        with inputs_ctx as pre_inputs:
            pin, patches = (candidate_pin(name, report) if pre_inputs is None
                            else candidate_pin(name, report, inputs=pre_inputs))
            with candidate_checkout(lock, name == 'android', source=src, expected_identity=expected_identity) as site_fd:
                registered_out = site / 'src/out' / out_name
                private_inputs = False
                if name == 'android':
                    src = site / 'src'
                    out = src / 'out' / ANDROID_CANDIDATE_OUTPUT
                    tracking = registered_out / '.aegis-ci'
                else:
                    out = src / 'out' / out_name
                    tracking = out / '.aegis-ci'
                if name == 'android':
                    for directory in (out, out / '.aegis', out / 'apks', tracking):
                        if directory.resolve() != directory or (directory.exists() and not directory.is_dir()):
                            raise ValueError(f'Android candidate output requires a physical directory: {directory}')
                    for control in (out / 'args.gn', tracking / 'build-number.json'):
                        if control.is_symlink() or (control.exists() and not control.is_file()):
                            raise ValueError(f'Android candidate output requires a regular file: {control}')
                    require_android_candidate_paths(out)
                output_lock = out / '.aegis/build.lock'
                output_locks = [output_lock]
                if name == 'android':
                    output_locks.append(registered_out / '.aegis/build.lock')
                if any(path.exists() or path.is_symlink() for path in output_locks):
                    raise ValueError('本地构建仍占用固定输出目录，禁止并行编译')
                if name == 'android':
                    from android_cipd import (
                        android_build_uses_private_inputs, require_legacy_android_output,
                        require_sync_solutions, retire_android_access_inputs, trusted_build_directory,
                    )
                    private_inputs = android_build_uses_private_inputs(site, src, descriptor=site_fd,
                                                                       expected_identity=expected_identity)
                    if not private_inputs:
                        retire_android_access_inputs(site, src, out)
                        require_legacy_android_output(site, src, out)
                        counter = tracking / 'build-number.json'
                        require_sync_solutions(site, [], files=[('src', counter.relative_to(src).as_posix())])
                        for directory in (registered_out, tracking):
                            if directory.exists():
                                trusted_build_directory(directory)
                        if counter.exists():
                            entry = counter.stat()
                            if os.name == 'posix' and (entry.st_uid not in (0, os.geteuid()) or entry.st_mode & 0o022):
                                raise ValueError(f'Untrusted Android candidate counter: {counter}')
                if not private_inputs:
                    output_volume = next(path for path in (out, *out.parents) if path.exists())
                    if shutil.disk_usage(output_volume).free < minimum * 1024**3:
                        raise ValueError('可用空间不足；不会自动清理源码、缓存或旧产物')
                if shutil.disk_usage(evidence).free < minimum * 1024**3:
                    raise ValueError(f'验收证据盘可用空间不足：{evidence}')
                if private_inputs:
                    from android_build_snapshot import create_snapshot, preflight_private_build, admit_registered_sync
                    from android_build_snapshot import private_job_directory, require_external_snapshot, require_free_space
                    driver = preflight_private_build()
                    configured_root = os.environ.get('AEGIS_ANDROID_PRIVATE_BUILD_ROOT')
                    if not configured_root:
                        raise ValueError('Set AEGIS_ANDROID_PRIVATE_BUILD_ROOT for private Android candidates')
                    snapshot_parent = private_job_directory(Path(configured_root))
                    require_external_snapshot(snapshot_parent, site, src)
                    require_free_space(snapshot_parent, minimum * 1024**3)
                    admission = admit_registered_sync(site, site_fd, driver)
                    runpy.run_path(str(BROWSER / 'scripts/ci/android_cipd.py'))['android_counter_path'](site)
                    snapshot_job = create_snapshot(site, snapshot_parent, profile=ANDROID_CANDIDATE_PROFILE,
                                                   minimum_free_gib=minimum, admission=admission, descriptor=site_fd)
                    src = snapshot_job / 'src'
                    out = src / 'out' / out_name
                    tracking = out / '.aegis-ci'
                    verify_repository_indexes(src, android=True)
                v8_base = git(src, 'rev-parse', pin['commit'] + ':v8')
                if not private_inputs:
                    for repo, revision in ((src, pin['commit']), (src / 'v8', v8_base)):
                        if git(repo, 'rev-parse', 'HEAD') == revision and shutil.disk_usage(repo).free < minimum * 1024**3:
                            raise ValueError(f'补丁源码盘可用空间不足：{repo}')
                apply_if_base(src, pin['commit'], patches, evidence / 'chromium-patches.log',
                              site_fd=site_fd, supervisor=supervisor)
                source_tree = verify_tree(src, pin['commit'], patches)
                apply_if_base(src / 'v8', v8_base, patches / 'v8', evidence / 'v8-patches.log',
                              site_fd=site_fd, supervisor=supervisor)
                v8_tree = verify_tree(src / 'v8', v8_base, patches / 'v8')
                source_head = git(src, 'rev-parse', 'HEAD')
                v8_head = git(src / 'v8', 'rev-parse', 'HEAD')
                source_states = ((src, source_head, source_tree), (src / 'v8', v8_head, v8_tree))
                dependencies_digest = None
                has_sync_marker = False
                if private_inputs:
                    from android_build_snapshot import verify_private_inputs, seal_private_inputs, verify_snapshot_source
                    result['androidInputs'] = verify_private_inputs(snapshot_job, site,
                        {'chromiumBase': pin['commit'], 'sourceHead': source_head,
                         'chromiumTree': source_tree, 'v8Tree': v8_tree}, ANDROID_CANDIDATE_PROFILE)
                    seal_private_inputs(snapshot_job, result['androidInputs'])
                    source_verification = verify_snapshot_source(snapshot_job, descriptor=site_fd)
                    for field in ('chromiumBase', 'sourceHead', 'chromiumTree', 'v8Tree'):
                        if source_verification.get(field) != result['androidInputs'][field]:
                            raise ValueError('Android private source context differs from its sealed ' + field)
                elif name == 'android':
                    result['androidSyncHostCpu'] = 'x64'
                    has_sync_marker = (
                        os.path.lexists(site / '.aegis-android-sync-architecture')
                        or os.path.lexists(src / '.git/aegis-android-sync-architecture')
                    )
                    if (src / '.git').exists() or has_sync_marker or (site / '.gclient').stat().st_size > 0:
                        dependencies_digest = android_dependency_digest(src, BROWSER, product_commit)
                        result['androidDependenciesSha256'] = dependencies_digest

                out.mkdir(parents=True, exist_ok=True)
                tracking.mkdir(parents=True, exist_ok=True)
                counter = tracking / 'build-number.json'
                cached = json.loads(counter.read_text(encoding='utf-8')) if counter.exists() else {}
                previous = build_version_floor(name, cached)
                if private_inputs:
                    guards = runpy.run_path(str(BROWSER / 'scripts/ci/android_cipd.py'))
                    durable_counter = guards['android_counter_path'](site)
                    previous = max(previous, json.loads(durable_counter.read_bytes())['number'])
                    legacy = registered_out / '.aegis-ci/build-number.json'
                    guards['require_sync_solutions'](site, [], files=[('src', str(legacy.relative_to(site / 'src')))])
                    if legacy.exists():
                        previous = max(previous, json.loads(legacy.read_bytes())['number'])
                app_info = out / 'Aegis Browser.app/Contents/Info.plist'
                committed_template = None
                if name == 'android':
                    committed_template = _git_blob(ROOT, f'{product_commit}:apps/browser/args/{args_name}',
                                                   BROWSER / 'args' / args_name)
                if mac_upstream:
                    version, number = mac_product_version(src, BROWSER, previous)
                elif name == 'android' and _git_supports_binary():
                    version, number = contract.validate_version(
                        src, BROWSER, previous, enforce_history=True, platform=name,
                        android_args=committed_template.decode('utf-8'), android_patches=patches,
                        android_metadata=committed_android_metadata(BROWSER, product_commit))
                else:
                    version, number = contract.validate_version(src, BROWSER, previous, enforce_history=True, platform=name)
                if name == 'android' and not private_inputs:
                    require_android_candidate_paths(out)
                    archive = archive_android_candidate_outputs(out, out / '.aegis-ci')
                    if archive:
                        result['previousBuildArchive'] = str(archive)
                record = {'number': number, 'version': version, 'runId': run_id}
                if name == 'mac':
                    # 安装序号须同时高于缓存与已有 App，产品版本本身可随新系列重置。
                    identity = contract.sparkle.read_product(
                        (src / contract.sparkle.PRODUCT_HEADER).read_text(encoding='utf-8'))
                    info = plistlib.loads(app_info.read_bytes()) if app_info.exists() else {}
                    record['macInstallSerial'] = check_mac_install_history(identity, cached, info)
                write_json(counter, record)
                if private_inputs:
                    guards['consume_android_number'](site, number, version, run_id, site_fd)
                result.update(chromium=pin, sourceHead=source_head, sourceTree=source_tree,
                              v8Head=v8_head, v8Tree=v8_tree, productVersion=version, status='building')
                write_json(state, result)
                baseline = {'productCommit': product_commit, 'productVersion': version,
                            'sourceTree': source_tree, 'v8Tree': v8_tree, 'platform': RELEASE_PLATFORM[name],
                            'nativeTargets': build_targets(name, features['features']),
                            'featureContractSha256': feature_hash, 'features': features['features']}
                if dependencies_digest is not None:
                    baseline['androidDependenciesSha256'] = dependencies_digest
                write_json(evidence / 'feature-baseline.json', baseline)
                args_file = out / 'args.gn'
                local_android = name == 'android' and not private_inputs
                old_args = args_file.read_bytes() if not local_android and args_file.exists() else None
                try:
                    template = BROWSER / 'args' / args_name
                    profile_script = None
                    if name == 'android':
                        template_input = evidence / 'gn-profile-input.gn'
                        replace_file(template_input, committed_template)
                        profile_script = evidence / 'android-build-profile.sh'
                        replace_file(profile_script, _git_blob(
                            ROOT, f'{product_commit}:apps/browser/scripts/android-build-profile.sh',
                            BROWSER / 'scripts/android-build-profile.sh'))
                        template_result = evidence / 'gn-profile-args.gn'
                        _execute_monitored_command(
                            ['bash', profile_script, '--default-args', template_input, host_arch], src,
                            evidence / 'gn-profile-template.log', evidence, minimum, stdout_path=template_result,
                            supervisor=supervisor)
                        gn_args = template_result.read_text(encoding='utf-8')
                    else:
                        gn_args = template.read_text(encoding='utf-8')
                    gn_args = re.sub(r'^use_siso\s*=.*$', '', gn_args, flags=re.M)
                    expected_args = gn_args + '\nuse_siso = false\nv8_enable_memory_corruption_api = false\n'
                    if name == 'android':
                        replace_file(args_file, expected_args.encode('utf-8'))
                    else:
                        args_file.write_text(expected_args, encoding='utf-8')
                    gn = src / 'buildtools' / {'mac': 'mac', 'windows': 'win', 'android': 'linux64'}[name] / ('gn.exe' if name == 'windows' else 'gn')
                    ninja = src / 'third_party/ninja' / ('ninja.exe' if name == 'windows' else 'ninja')
                    targets = baseline['nativeTargets']
                    if local_android:
                        (out / 'apks/ChromePublic.apk').unlink(missing_ok=True)
                    if private_inputs:
                        from android_build_snapshot import check_snapshot_lease
                        check_snapshot_lease(snapshot_job, src, site_fd, require_inputs=True,
                                             profile=ANDROID_CANDIDATE_PROFILE)
                    if name == 'windows':
                        run([sys.executable, '-B', BROWSER / 'scripts/bootstrap-torrent-deps.py',
                             '--root', src / 'third_party/aegis_libtorrent'],
                            src, evidence / 'torrent-dependencies.log', out, minimum)
                    if name == 'android':
                        run(['/bin/bash', BROWSER / 'scripts/build-android-torrent.sh', out],
                            src, evidence / 'android-torrent.log', out, minimum,
                            site_fd=site_fd, supervisor=supervisor)
                    run([gn, 'gen', out, '--check'], src, evidence / 'gn.log', out, minimum,
                        site_fd=site_fd, supervisor=supervisor)
                    if name == 'android' and gn.is_file():
                        _execute_monitored_command(['bash', profile_script, '--verify', out, 'default', gn],
                                                   src, evidence / 'gn-profile.log', out, minimum,
                                                   site_fd=site_fd, supervisor=supervisor)
                        require_android_candidate_paths(out)
                    if name == 'android':
                        core_script = evidence / 'build-android-access-core.sh'
                        replace_file(core_script, _git_blob(
                            ROOT, f'{product_commit}:apps/browser/scripts/build-android-access-core.sh',
                            BROWSER / 'scripts/build-android-access-core.sh'))
                        core = ['/bin/bash', core_script, src, out, '--product', ROOT, product_commit]
                        run(core, src, evidence / 'android-access-core.log', out, minimum,
                            site_fd=site_fd, supervisor=supervisor)
                    try:
                        jobs = max(1, int(config.get('jobs', 6)))
                        run([ninja, '-C', out, '-j', str(jobs), *targets], src,
                            evidence / 'build.log', out, minimum, site_fd=site_fd, supervisor=supervisor)
                    finally:
                        if name == 'android' and os.path.lexists(out.parent / '.aegis-access-input'):
                            subprocess.run([*core, '--cleanup'], cwd=src, check=True, stdin=subprocess.DEVNULL)
                    if name == 'mac':
                        build_mac_coordinator(src, gn, ninja, jobs, evidence, minimum)
                    if name == 'android':
                        require_android_candidate_paths(out)
                        if args_file.read_text(encoding='utf-8') != expected_args:
                            raise ValueError('Android candidate GN arguments changed during compilation')
                        if gn.is_file():
                            _execute_monitored_command(['bash', profile_script, '--verify', out, 'default', gn],
                                                       src, evidence / 'gn-profile-after.log', out, minimum,
                                                       site_fd=site_fd, supervisor=supervisor)
                        if dependencies_digest is not None and android_dependency_digest(
                                src, BROWSER, product_commit) != dependencies_digest:
                            raise ValueError('Android Git dependencies changed during compilation')
                        if not all(checkout_matches(*item) for item in source_states):
                            raise ValueError('Android Chromium or V8 source changed during compilation')
                        if git(ROOT, 'rev-parse', 'HEAD') != product_commit or product_status(ROOT):
                            raise ValueError('Android product checkout changed during compilation')
                    result['build'] = 'passed'
                    if name != 'android':
                        product = out / {'windows': 'resources.pak', 'mac': 'Aegis Browser.app'}[name]
                        run([sys.executable, '-B', BROWSER / 'scripts/verify-file-viewer-resources.py',
                             '--product', '--src', src, '--out', out, product],
                            src, evidence / 'product-resources.log', out, minimum,
                            site_fd=site_fd, supervisor=supervisor)
                        for target in (*targets[1:3], 'aegis_torrent_unittests'):
                            binary = out / (target + ('.exe' if name == 'windows' else ''))
                            args = [binary, '--test-launcher-jobs=2', '--test-launcher-print-test-stdio=always']
                            if target == 'aegis_torrent_unittests':
                                report = Path(tempfile.mkdtemp(prefix='torrent-', dir=evidence)) / 'summary.json'
                                args += ['--test-launcher-retry-limit=0', '--test-launcher-summary-output=' + str(report)]
                            run(args, src, evidence / (target + '.log'), out, minimum)
                            if target == 'aegis_torrent_unittests':
                                result['torrentCases'] = torrent_cases(json.loads(report.read_text(encoding='utf-8')))
                        link = next(feature for feature in baseline['features'] if feature['id'] == 'aegis-link-desktop-sync')
                        result['linkTests'] = run_filtered_tests(
                            link, name, src, out, evidence, minimum, prefix='link-', suite='账号同步')
                        workspace = next(feature for feature in baseline['features'] if feature['id'] == 'kAegisAgentBrowserTools')
                        result['workspaceTests'] = run_workspace_tests(workspace, name, src, out, evidence, minimum)
                        assistant = next(feature for feature in baseline['features']
                                         if feature['id'] == 'desktop-assistant-workpage')
                        result['assistantTests'] = run_filtered_tests(
                            assistant, name, src, out, evidence, minimum, prefix='assistant-', suite='助手工作页')
                        result['desktopEntryTests'] = run_desktop_entry_tests(
                            baseline['features'], name, src, out, evidence, minimum, mac_inputs=mac_inputs)
                        gesture = next(feature for feature in baseline['features'] if feature['id'] == 'MouseGestures')
                        result['gestureTests'] = run_gesture_tests(gesture, name, src, out, evidence, minimum)
                        result['nativeTests'] = 'passed'
                    else:
                        result['nativeTests'] = 'pending_device_execution'
                    artifact = evidence / ('candidate.zip' if name == 'mac' else 'candidate.exe' if name == 'windows' else 'candidate.apk')
                    if name == 'mac':
                        app = out / 'Aegis Browser.app'
                        contract.sparkle.verify_product(plistlib.loads(app_info.read_bytes()), *identity)
                        if mac_upstream:
                            dmg_spec = importlib.util.spec_from_file_location('macos_dmg', ROOT / 'scripts/release/macos-dmg.py')
                            dmg = importlib.util.module_from_spec(dmg_spec)
                            dmg_spec.loader.exec_module(dmg)
                            for index, command in enumerate(dmg.sign_plan(app, '-')):
                                run(command, src, evidence / f'candidate-sign-{index}.log', out, minimum)
                        else:
                            run(['bash', BROWSER / 'scripts/sign-chromium-app.sh', app, out], src, evidence / 'gcsa-sign.log', out, minimum)
                        run(['ditto', '-c', '-k', '--sequesterRsrc', '--keepParent', app, artifact], src, evidence / 'package.log', evidence, minimum)
                    else:
                        built = out / ('mini_installer.exe' if name == 'windows' else 'apks/ChromePublic.apk')
                        if private_inputs:
                            from android_build_snapshot import revalidate_private_inputs
                            if verify_snapshot_source(snapshot_job, descriptor=site_fd) != source_verification:
                                raise ValueError('Android private source context changed during compilation')
                            revalidate_private_inputs(snapshot_job, result['androidInputs'], descriptor=site_fd)
                        elif local_android:
                            require_legacy_android_output(site, src, out)
                            if built.is_symlink() or not built.is_file():
                                raise ValueError(f'Android candidate build did not produce an APK: {built}')
                        if name == 'android':
                            run([sys.executable, '-B', BROWSER / 'scripts/verify-file-viewer-resources.py',
                                 '--product', '--src', src, '--out', out, built],
                                src, evidence / 'product-resources.log', out, minimum,
                                site_fd=site_fd, supervisor=supervisor)
                        if name == 'windows':
                            run([sys.executable, '-B', src / 'chrome/tools/build/win/aegis_assistant.py', out],
                                src, evidence / 'assistant-package.log', out, minimum)
                            result.update(packageKind='browser-with-assistant', assistantRuntimeIncluded=True)
                        shutil.copy2(built, artifact)
                    result.update(artifact=artifact.name, artifactSha256=sha256(artifact), status='runtime_pending')
                    write_json(state, result)
                    accepted = collect_runtime_receipt(
                        config.get('acceptanceCommand'), artifact, src, out, evidence, minimum, result, baseline,
                        features, site_fd=site_fd, supervisor=supervisor, android_config=config if name == 'android' else None)
                    if git(ROOT, 'rev-parse', 'HEAD') != product_commit or product_status(ROOT):
                        raise ValueError('验收期间产品提交或文件发生变化')
                    for checkout, commit, tree in source_states:
                        if (not checkout_matches(checkout, commit, tree)
                                or git(checkout, 'status', '--porcelain', '--ignore-submodules=all')):
                            raise ValueError('验收期间Chromium或V8源码发生变化')
                    if dependencies_digest is not None and android_dependency_digest(
                            src, BROWSER, product_commit) != dependencies_digest:
                        raise ValueError('Android Git dependencies changed during runtime acceptance')
                    if private_inputs:
                        revalidate_private_inputs(snapshot_job, result['androidInputs'], descriptor=site_fd)
                    verify_accepted_artifact(artifact, result['artifactSha256'])
                    write_json(evidence / 'acceptance.json', accepted)
                    result.update(status='candidate_validated', nativeTests='passed', runtimeAcceptance='passed')
                finally:
                    if not local_android:
                        if old_args is None:
                            args_file.unlink(missing_ok=True)
                        else:
                            args_file.write_bytes(old_args)
    except Exception as error:
        result.update(status='failed', error=str(error))
        raise
    finally:
        if previous_umask is not None:
            os.umask(previous_umask)
        result['finishedAt'] = now()
        write_json(state, result)


def summary(evidence):
    lines = ['# Chromium 候选证据', '']
    upstream = evidence / 'upstream/latest.json'
    if upstream.exists():
        report = json.loads(upstream.read_text(encoding='utf-8'))
        lines += [f"官方采集：{report.get('status')}；错误：{len(report.get('errors', []))}", '']
        for name, pin in report.get('candidates', {}).items():
            lines.append(f"- {name}：{pin['version']}（{pin['commit']}）")
        if report.get('securityAssessment') == 'not-performed' or 'unresolvedExploited' not in report:
            lines.append('- 尚未核验已遭利用漏洞的公告与候选版本的对应关系。')
        for entry in report.get('unresolvedExploited', []):
            lines.append('- 尚未验证安装修复：' + ', '.join(entry['cves']))
    state = evidence / 'result.json'
    if state.exists():
        result = json.loads(state.read_text(encoding='utf-8'))
        lines += ['', f"平台：{result['platform']}；阶段：{result['status']}",
                  f"实际运行验收：{result['runtimeAcceptance']}；正式发布：未执行。"]
        if result.get('androidToolchainAttestation') == 'pending':
            lines.append('原生 x64 构建机切换还需核验已安装的 DEPS 工具包身份。')
        if result.get('error'):
            lines.append('失败原因：' + result['error'])
    text = '\n'.join(lines) + '\n'
    evidence.mkdir(parents=True, exist_ok=True)
    replace_file(evidence / 'summary.md', text.encode('utf-8'))
    if os.environ.get('GITHUB_STEP_SUMMARY'):
        with open(os.environ['GITHUB_STEP_SUMMARY'], 'a', encoding='utf-8') as output:
            output.write(text)
    print(text)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['build', 'summary', 'verify-upload', 'check-mac-config'])
    parser.add_argument('--platform', choices=PLATFORMS)
    parser.add_argument('--mac-upstream', action='store_true')
    parser.add_argument('--evidence', type=Path, required=True)
    options = parser.parse_args()
    if options.command == 'check-mac-config':
        config = read_build_config(mac_upstream=True)
        mac_access_inputs(config, Path(config['sourceRoot']), options.evidence)
    elif options.command == 'build':
        if not options.platform:
            parser.error('build 需要 --platform')
        build(options.platform, options.evidence.resolve(), mac_upstream=options.mac_upstream)
    elif options.command == 'verify-upload':
        verify_candidate_upload_tree(Path(os.environ['GITHUB_WORKSPACE']), options.evidence)
    else:
        summary(options.evidence.resolve())


if __name__ == '__main__':
    main()
