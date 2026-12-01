#!/usr/bin/env python3
"""专用构建机的三平台候选流程；失败保留源码、产物及日志。"""
import argparse
import ast
from configparser import ConfigParser
from contextlib import ExitStack, contextmanager, nullcontext
from functools import partial
import datetime as dt
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import platform
import plistlib
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tarfile
import tempfile
import time

ROOT = Path(__file__).resolve().parents[4]
BROWSER = ROOT / 'apps/browser'
PLATFORMS = {
    'mac': ('Mac', 'Darwin', {'arm64'}, 'aegis-release.gn', 'AegisRelease'),
    'windows': ('Windows', 'Windows', {'amd64', 'x86_64'}, 'aegis-windows.gn', 'AegisRelease'),
    'android': ('Android', 'Linux', {'aarch64', 'arm64', 'amd64', 'x86_64'}, 'aegis-android.gn', 'AegisAndroidCandidate'),
}
REQUIRED_CHECKS = {'native_tests', 'browser_smoke', 'actor_permissions', 'v8_security_regressions'}

spec = importlib.util.spec_from_file_location('release_contract', BROWSER / 'scripts/release-contract.py')
contract = importlib.util.module_from_spec(spec)
spec.loader.exec_module(contract)


def now():
    return dt.datetime.now(dt.timezone.utc).isoformat()


def replace_file(path, content):
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=f'.{path.name}.')
    temporary = Path(name)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(content)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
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
    executable = system_tool('git.exe' if os.name == 'nt' else 'git')
    if os.name == 'nt' and Path(executable).suffix.lower() != '.exe':
        raise ValueError('Windows Git 必须是原生 EXE，不能经过批处理解释器')
    return executable


def git(src, *args, env=None, binary=False):
    """执行脚本选定的 Git 操作；参数保持独立字面值，不接受远端提供的命令或工具。"""
    # 可执行文件来自构建机可信 PATH 并解析为绝对路径；调用方固定 Git 操作，环境仅承载隔离设置。
    # 路径和对象表达式必须保持原值，不能 shell 引号转义；真实进程回归覆盖空格、& 和 ^。
    # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit.dangerous-subprocess-use-audit, python.lang.security.audit.dangerous-subprocess-use-tainted-env-args.dangerous-subprocess-use-tainted-env-args
    output = subprocess.check_output([git_executable(), '--no-replace-objects', '-C', str(src), *args],  # nosec B603
                                     env=env, text=not binary, shell=False)
    return output if binary else output.strip()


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


def series(directory):
    names = [s.strip() for s in (directory / 'series').read_text().splitlines()
             if s.strip() and not s.lstrip().startswith('#')]
    if not names or len(names) != len(set(names)):
        raise ValueError('补丁列表为空或重复')
    for name in names:
        if Path(name).name != name or '..' in name or '\\' in name:
            raise ValueError('不安全的补丁路径：' + name)
        if not (directory / name).is_file():
            raise ValueError('补丁不存在：' + name)
    return names


def apply_if_base(src, base, patches, log, supervisor=None):
    """只在干净官方基线上首次应用补丁；冲突保留 git am 现场。"""
    if git(src, 'status', '--porcelain', '--ignore-submodules=all'):
        raise ValueError('源码不干净，禁止覆盖补丁冲突现场')
    if git(src, 'rev-parse', 'HEAD') != base:
        return  # 已迁移的源码随后必须通过完整树比对。
    with log.open('w', encoding='utf-8') as output:
        for name in series(patches):
            output.write('正在应用：' + name + '\n')
            output.flush()
            # 固定 am 子命令；series 已拒绝目录穿越，补丁来自本次已审查的产品输入。
            # 构建机 PATH 与源码配置属于本机信任边界，不能借此执行远端提供的工具或 shell 文本。
            # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit.dangerous-subprocess-use-audit, python.lang.security.audit.dangerous-subprocess-use-tainted-env-args.dangerous-subprocess-use-tainted-env-args
            argv = [git_executable(), '--no-replace-objects', '-C', str(src), '-c', 'user.name=Aegis CI',
                    '-c', 'user.email=aegis-ci@users.noreply.github.com', 'am', '--3way', str(patches / name)]
            if supervisor is not None:
                with supervised_linux_command(argv, src, output, subprocess.STDOUT, supervisor) as process:
                    code = process.wait()
            else:
                code = subprocess.run(argv, stdout=output, stderr=subprocess.STDOUT, shell=False).returncode  # nosec B603
            if code:
                raise RuntimeError('补丁冲突已保留：' + name)


def verify_tree(src, base, patches):
    """从已同步的官方基线离线重放补丁，要求完整源码树一致，不自动补取缺失对象。"""
    offline_env = dict(os.environ, GIT_NO_LAZY_FETCH='1')
    if git(src, 'status', '--porcelain', '--ignore-submodules=all', env=offline_env):
        raise ValueError('源码有未保存的改动或冲突，保留现场后停止：' + str(src))
    original_objects = git(src, 'rev-parse', '--path-format=absolute', '--git-path', 'objects', env=offline_env)
    with tempfile.TemporaryDirectory(prefix='aegis-ci-verify-') as directory:
        temporary = Path(directory)
        objects = temporary / 'objects'
        (objects / 'info').mkdir(parents=True)
        # 共享对象库保持只读；路径文件固定 LF，避免 Windows 的 CR 被 Git 当作路径的一部分。
        # 缺失对象应使校验失败，不能通过自动联网掩盖不完整输入；中间对象只写入临时目录。
        (objects / 'info/alternates').write_text(
            Path(original_objects).as_posix() + '\n', encoding='utf-8', newline='\n')
        env = dict(offline_env, GIT_INDEX_FILE=str(temporary / 'index'),
                   GIT_OBJECT_DIRECTORY=str(objects))
        git(src, 'read-tree', base, env=env)
        for name in series(patches):
            git(src, 'apply', '--cached', '--whitespace=nowarn', str(patches / name), env=env)
        expected = git(src, 'write-tree', env=env)
        actual = git(src, 'rev-parse', 'HEAD^{tree}', env=offline_env)
        if expected != actual:
            raise ValueError('构建机源码与本次候选补丁不一致，禁止编译旧源码')
        return actual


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
    marker = android_sync_root(src) / '.aegis-android-sync-architecture'
    recovery = 'Run fetch-chromium.sh --android-sync once to record this checkout and its dependency selection.'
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
    'src/buildtools/third_party/mold/cipd:chromium/buildtools/third_party/mold/mold',
)


GCLIENT_SELECTION_FIELDS = frozenset({'name', 'custom_vars'})
GCLIENT_PROFILE_FIELDS = GCLIENT_SELECTION_FIELDS | {'custom_deps', 'deps_file', 'custom_hooks', 'url', 'protocol_override'}
GCLIENT_IGNORED_FIELDS = frozenset({'managed', 'safesync_url'})


def gclient_solution_value(field, value, constants, selection_only):
    if field == 'url':
        try:
            return local_gclient_value(value, constants)
        except (TypeError, ValueError):
            # Only a cold tool-pin verification needs to contact this remote.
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
        # URL and hook settings do not participate in the desktop classification.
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
                # Names in literal list/tuple concatenations cannot escape or mutate here.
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
        # Includes augmented assignments, indexed writes, calls and escaped aliases.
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
def pinned_deps_file(checkout, pin, filename, fetch_url):
    """Open an exact DEPS blob locally, or fetch its commit in a private repository for sync preflight."""
    revision = f'{pin}:{filename}'
    offline = dict(os.environ, GIT_NO_LAZY_FETCH='1')
    try:
        text = git(checkout, 'show', revision, env=offline)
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


def verify_android_tool_versions(src, overrides, sync_source=None, protocol=None, *, selection=None):
    controls = {'checkout_android', 'checkout_x64', 'checkout_linux', 'checkout_pgo_profiles', 'non_git_source', 'host_cpu', 'host_os'}
    candidates = overrides.keys() - controls
    if not candidates:
        return
    pin = sync_source[0] if sync_source else read_committed_android_pin(BROWSER, 'HEAD')['commit']
    if not re.fullmatch('[0-9a-f]{40}', pin):
        raise ValueError('Invalid Android Chromium pin')
    with pinned_deps_file(src, pin, 'DEPS', sync_source and sync_source[1]) as (root, declarations):
        defaults, selectors = android_deps_selectors(declarations)
        selected = candidates & (selectors | {name for name in candidates if name.endswith(('_version', '_revision', '_package'))})
        unresolved = selected - defaults.keys()
        if unresolved:
            profile, exclusions = selection or (overrides, set())
            env = os.environ if sync_source and sync_source[1] else dict(os.environ, GIT_NO_LAZY_FETCH='1')
            inactive, _, _, _ = android_gitlink_plan(root, 'src', {}, profile, env, pinned_revision=pin)
            inactive.update(exclusions)
            # Search the DEPS files named by the pinned Chromium commit. Variable
            # names do not always carry the declaring project's name.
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
                    row = git(root, 'ls-tree', pin, '--', str(path), env=env)
                    if not row.startswith('160000 commit '):
                        continue
                    child_pin = row.split()[2]
                    url = None
                    if sync_source and sync_source[1]:
                        url = git(root, 'config', '--blob', f'{pin}:.gitmodules', '--get', f'submodule.{path}.url')
                        url = gclient_repository_url(url, protocol)
                    with pinned_deps_file(src / path, child_pin, filename, url) as (_, child):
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


def read_gclient_configuration(gclient, selection_only=False):
    configuration = {}
    constants = {}
    fields = {'target_os', 'target_os_only', 'target_cpu', 'target_cpu_only', 'solutions', 'hooks'}
    selected_fields = {'target_os', 'solutions'} if selection_only else fields
    if gclient.is_file():
        statements = ast.parse(gclient.read_bytes(), filename=str(gclient)).body
        platform_literals = gclient_platform_literals(statements, selected_fields)
        readonly_maps = readonly_gclient_maps(statements)
        for statement in statements:
            if isinstance(statement, (ast.Assign, ast.AugAssign)):
                # Even an unused assignment is evaluated by gclient. Validate
                # calls inside ignored solution fields and augmented values too.
                for node in ast.walk(statement.value):
                    if isinstance(node, ast.NamedExpr) or (isinstance(node, ast.Call)
                            and not read_only_gclient_setting_call(node, constants)
                            and not (isinstance(node.func, ast.Name) and node.func.id in {'Var', 'Str'}
                                     and len(node.args) == 1 and not node.keywords)):
                        raise ValueError(f'Unsupported gclient selection statement: {gclient}:{statement.lineno}')
            # The literal reader does not track shared mutable Python objects.
            if isinstance(statement, (ast.Assign, ast.AugAssign)) and any(
                    isinstance(node, ast.Name) and node.id in selected_fields for node in ast.walk(statement.value)):
                raise ValueError(f'Unsupported gclient selection alias: {gclient}:{statement.lineno}')
            if isinstance(statement, ast.Assign) and all(isinstance(target, ast.Name) for target in statement.targets):
                selected = selected_fields.intersection(target.id for target in statement.targets)
                if selected and len(statement.targets) != 1:
                    raise ValueError(f'Unsupported gclient selection alias: {gclient}:{statement.lineno}')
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
                    raise ValueError(f'Unsupported gclient selection update: {gclient}:{statement.lineno}')
                if name == 'solutions':
                    configuration[name] += gclient_solutions(statement.value, constants, selection_only)
                else:
                    configuration[name] += local_gclient_value(statement.value, constants)
            elif isinstance(statement, (ast.Import, ast.ImportFrom)):
                aliases = {entry.asname or entry.name.split('.')[0] for entry in statement.names}
                if '*' in aliases or aliases.intersection(selected_fields):
                    raise ValueError(f'Unsupported gclient selection import: {gclient}:{statement.lineno}')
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
                raise ValueError(f'Unsupported gclient selection statement: {gclient}:{statement.lineno}')
    return configuration


def android_gclient_profile(src, sync_architecture, *, require_android=True, verify_sync=False, selection_only=False,
                           gclient_file=None, validate_tools=True, sync_source=None, configuration=None):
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
                # A dynamic solution URL is deliberately left unevaluated. The
                # sync launcher supplies a remote for this exact-commit DEPS lookup.
                url = solution.get('url')
                sync_source = (sync_source[0], gclient_repository_url(sync_source[1] if url is None else url, protocol))
            verify_android_tool_versions(src, solution.get('custom_vars') or {}, sync_source, protocol,
                                         selection=(variables, excluded_deps))
        if solution.get('deps_file', 'DEPS') != 'DEPS':
            raise ValueError(f'Android sync requires the default Chromium DEPS file in {gclient}')
        if (variables['host_cpu'] != 'x64' or variables['host_os'] != 'linux'
                or not (variables['non_git_source'] is True or variables['non_git_source'] == 'True')):
            raise ValueError(f'Android sync requires host_cpu=x64, host_os=linux and non_git_source=true in {gclient}')
        if not all(variables[key] is True or variables[key] == 'True' for key in ('checkout_linux', 'checkout_x64')):
            raise ValueError(f'Android sync requires checkout_linux and checkout_x64 host dependencies in {gclient}')
    return variables, excluded_deps


def verify_generated_android_gn_args(checkout, declarations, variables, evaluate):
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
    if path.is_symlink() or not path.is_file() or path.resolve() != path:
        raise ValueError(f'Missing or unsafe generated Android gclient GN configuration: {path}')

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
    generated = path.read_bytes()
    if generated != '\n'.join(expected).encode('utf-8'):
        raise ValueError(f'Generated Android gclient GN configuration differs from Chromium DEPS: {path}')
    return hashlib.sha256(generated).hexdigest()


def android_gitlink_plan(checkout, gclient_path, inherited, profile, env, *, pinned_revision=None):
    """Read the checked-in Git dependency metadata for the Linux Android configuration."""
    revision = pinned_revision or 'HEAD'
    modules = ConfigParser(interpolation=None, strict=False)
    if git(checkout, 'ls-tree', revision, '--', '.gitmodules', env=env):
        # git config strips the quotes used by gclient's expression parser.
        modules.read_string(git(checkout, 'show', f'{revision}:.gitmodules', env=env))
    variables = {}
    recursedeps = set()
    declarations = {}
    if git(checkout, 'ls-tree', revision, '--', 'DEPS', env=env):
        deps = ast.parse(git(checkout, 'show', f'{revision}:DEPS', env=env))
        for statement in deps.body:
            if not isinstance(statement, ast.Assign):
                continue
            names = {target.id for target in statement.targets if isinstance(target, ast.Name)}
            for name in names & {'vars', 'gclient_gn_args_file', 'gclient_gn_args'}:
                declarations[name] = statement.value
            if 'vars' in names and isinstance(statement.value, ast.Dict):
                variables.update({ast.literal_eval(key): value.value
                                  for key, value in zip(statement.value.keys, statement.value.values)
                                  if isinstance(value, ast.Constant) and isinstance(value.value, (bool, str))})
            if 'recursedeps' in names:
                for entry in ast.literal_eval(statement.value):
                    path = entry[0] if isinstance(entry, (list, tuple)) else entry
                    recursedeps.add(path.removeprefix(gclient_path + '/'))
    # gclient gives inherited variables precedence over a child's standalone defaults.
    variables.update(inherited)
    variables.update(profile)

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
    if pinned_revision is None and gclient_path == 'src':
        generated = verify_generated_android_gn_args(checkout, declarations, variables, evaluate)
    return optional, recursedeps, variables, generated


def android_dependency_digest(src, browser, product_commit=None):
    product_commit = product_commit or git(browser, 'rev-parse', 'HEAD')
    rules = git(browser, 'show', f'{product_commit}:./config/source-identity-excludes', binary=True)
    with tempfile.TemporaryDirectory(prefix='aegis-android-ignores-') as directory:
        excludes = Path(directory) / 'source-identity-excludes'
        excludes.write_bytes(rules)
        pin = read_committed_android_pin(browser, product_commit)
        architecture = android_sync_architecture(src, pin['commit'])
        return digest_android_git_checkouts(src, excludes, architecture, pin['commit'])


def trusted_ignored_android_directories(checkout, directories, tracked, env):
    if not directories:
        return set()
    records = iter(git_records(checkout, 'check-ignore', '--no-index', '-v', '-z', '--stdin',
                               stdin=b'\0'.join(directories) + b'\0', env=env, allowed_status=(0, 1)))
    return {path.rstrip(b'/') + b'/' for origin, _, rule, path in zip(records, records, records, records, strict=True)
            if origin in tracked and not rule.startswith(b'!')}


def verify_android_ignore_sources(checkout, paths, env):
    # Discover rules before invoking the normal untracked scan. The only
    # pruning rule here is the build directory excluded by trusted rules.
    files = ('.gitignore', ':(glob)**/.gitignore', *(p for p in paths if p != '.'))
    tracked = set(git_records(checkout, 'ls-files', '--cached', '-z', '--', *files, env=env))
    prune = ()
    if (checkout / 'out').is_dir() and trusted_ignored_android_directories(checkout, [b'out/'], tracked, env):
        prune = ('--exclude=/out/',)
    untracked = list(git_records(checkout, 'ls-files', '--others', '-z', *prune, '--', *files, env=env))
    if not untracked:
        return
    # Ignore rules inside an already-excluded output directory do not
    # participate in Git's untracked scan. Only trust a tracked rule to
    # establish that an untracked ignore file lives in such a directory.
    explained = set()
    for start in range(0, len(untracked), 64):
        batch = untracked[start:start + 64]
        parents = [item.rsplit(b'/', 1)[0] + b'/' for item in batch if b'/' in item]
        explained.update(trusted_ignored_android_directories(checkout, parents, tracked, env))
    for path in untracked:
        if b'/' in path and path.rsplit(b'/', 1)[0] + b'/' in explained:
            continue
        raise ValueError(f'Untracked Android ignore rule can hide build inputs: {checkout / os.fsdecode(path)}')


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
            # enable-android-gclient.sh intentionally omits these desktop-only checkouts.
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
                # Chromium's DEPS uses a Windows-only gitlink with a separate Linux CIPD child.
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
        # Each populated gitlink was verified in its own checkout, even if its parent index hides it.
        status = git(checkout, '-c', 'core.fileMode=true', '-c', 'core.symlinks=true', 'status', '--porcelain=v2', '-z',
                     '--untracked-files=no', '--ignore-submodules=dirty', '--', *paths, env=offline)
        drift = [entry for entry in status.split('\0') if entry and not (
            entry.startswith('1 .D ') and entry.split(' ', 8)[8] in absent)]
        verify_android_ignore_sources(checkout, paths, offline)
        # Use the checkout's .gitignore files and the committed policy, excluding .git/info/exclude.
        untracked = git_records(checkout, 'ls-files', '--others', '--exclude-per-directory=.gitignore',
                                f'--exclude-from={excludes}', '-z', '--', *paths, env=offline)
        drift.extend('? ' + os.fsdecode(path) for path in untracked)
        if drift:
            raise ValueError(f'Android source or Git dependencies differ from the pinned checkout: {checkout}\n'
                             + '\n'.join(drift))
        # Git's clean filters and index stat cache can hide different bytes.
        # Compare raw content to HEAD, streaming large blobs without fetching them.
        for row in git_records(checkout, 'ls-tree', '-rz', 'HEAD', env=offline):
            metadata, relative = row.split(b'\t', 1)
            mode, kind, oid = metadata.split()
            if kind != b'blob':
                continue
            path = checkout / os.fsdecode(relative)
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
                raise ValueError(f'Android tracked build input bytes differ from HEAD: {path}')

    # V8 has its own patched tree; use that tree's gitlinks instead of Chromium's V8 revision.
    verify_checkout(src, {}, synced=True, excluded='v8')
    verify_checkout(src / 'v8', {}, synced=False)
    state = {'checkouts': populated, 'profile': profile, 'syncHostCpu': sync_architecture,
             'gclientGnArgsSha256': generated_gn_digest, 'excludedDeps': sorted(excluded_deps)}
    return hashlib.sha256(json.dumps(state, sort_keys=True).encode()).hexdigest()


def read_candidate_pin(name, browser=BROWSER, *, require_override=False):
    # 不同平台发布补丁号可能不同；可在审核后的候选分支提供独立 pin 与补丁目录。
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


@contextmanager
def committed_android_inputs(browser, product_commit):
    pin = read_committed_android_pin(browser, product_commit)
    root = Path(git(browser, 'rev-parse', '--show-toplevel')).resolve()
    tree = (browser.resolve().relative_to(root) / pin['patchDirectory']).as_posix()
    # Replay committed files from a private directory, independent of the checkout's index flags.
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
    if not receipt.get('evidenceFiles'):
        raise ValueError('验收记录缺少实际日志文件')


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


def verify_uploadable_evidence(receipt, evidence):
    root = evidence.resolve()
    references = list(receipt['evidenceFiles'])
    references.extend(check['file'] for check in receipt.get('featureChecks', {}).values() if 'file' in check)
    for item in references:
        path = Path(item)
        if path.anchor or PureWindowsPath(item).anchor or any(part.startswith('.') for part in path.parts):
            raise ValueError('候选上传要求可见的相对验收日志路径：' + item)
        if len(path.parts) == 1 and path.name.casefold() in {'result.json', 'summary.md'}:
            raise ValueError('候选验收日志不能占用工作流保留路径：' + item)
        absolute = root / path
        resolved = absolute.resolve()
        if not resolved.is_relative_to(root) or resolved != absolute or not absolute.is_file() or not absolute.stat().st_size:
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
def supervised_linux_command(argv, cwd, stdout, stderr, supervisor, env=None):
    """Drain the native supervisor before the caller can release the checkout lock."""
    process = None
    interrupted = None

    def cancel(signum, _frame):
        nonlocal interrupted
        if interrupted is None:
            interrupted = signum
            if process is not None:
                process.terminate()

    previous = {sig: signal.signal(sig, cancel) for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
    try:
        process = subprocess.Popen([sys.executable, '-B', '-c', supervisor, *argv], cwd=cwd,
                                   stdout=stdout, stderr=stderr, start_new_session=True, shell=False, env=env)
        if interrupted is not None:
            process.terminate()
        yield process
    finally:
        try:
            if process is not None and process.poll() is None:
                process.terminate()
                process.wait()
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)
    if interrupted is not None:
        raise InterruptedError(f'Candidate command interrupted by signal {interrupted}')


def run(command, cwd, log, source, minimum, *, allow_path_lookup=True, stdout_path=None, supervisor=None, env=None):
    argv = command_argv(command, allow_path_lookup=allow_path_lookup)
    with ExitStack() as files:
        log.unlink(missing_ok=True)
        stream = files.enter_context(log.open('x', encoding='utf-8'))
        stdout = stream if stdout_path is None else files.enter_context(tempfile.TemporaryFile())
        stderr = subprocess.STDOUT if stdout_path is None else stream
        options = {'creationflags': subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == 'nt' else {'start_new_session': True}
        if sys.platform == 'linux':
            if supervisor is None:
                supervisor = git(BROWSER, 'show', 'HEAD:apps/browser/scripts/build_processes.py')
            process = files.enter_context(supervised_linux_command(argv, cwd, stdout, stderr, supervisor, env=env))
        else:
            process = subprocess.Popen(argv, cwd=cwd, stdout=stdout, stderr=stderr, shell=False, env=env, **options)
        started = time.monotonic()
        while process.poll() is None:
            if shutil.disk_usage(source).free < minimum * 1024**3 or time.monotonic() - started > 23 * 3600:
                if os.name == 'nt':
                    subprocess.run([windows_system_executable('taskkill.exe'), '/PID',
                                    str(process.pid), '/T', '/F'], check=False)
                elif sys.platform == 'linux':
                    process.terminate()
                else:
                    os.killpg(process.pid, signal.SIGTERM)
                    try:
                        process.wait(timeout=15)
                    except subprocess.TimeoutExpired:
                        os.killpg(process.pid, signal.SIGKILL)
                process.wait()
                raise RuntimeError('空间不足或执行超时，已停止并保留全部文件')
            time.sleep(2)
        if stdout_path is not None:
            stdout.seek(0)
            replace_file(stdout_path, stdout.read())
        if process.returncode:
            raise RuntimeError(f'命令退出 {process.returncode}，见 {log.name}')


def check_lab_adb(config, evidence):
    if 'androidAdb' in config and config['androidAdb'] is None:
        return None  # Device service adapters manage their own remote connection.
    # Use the ADB smart socket directly: an adb CLI probe can start a daemon
    # on connection failure or kill a lab server on protocol-version mismatch.
    spec = os.environ.get('ADB_SERVER_SOCKET')
    if not spec:
        host = os.environ.get('ANDROID_ADB_SERVER_ADDRESS') or 'localhost'
        port = os.environ.get('ANDROID_ADB_SERVER_PORT') or '5037'
        spec = f'tcp:{host}:{port}'
    kind, _, address = spec.partition(':')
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
    # 'adb version' reads the local client version without contacting any server.
    if config.get('androidAdb') and not Path(executable).is_absolute():
        raise ValueError('androidAdb must be an absolute executable path')
    argv = command_argv([Path(executable).absolute(), 'version'], allow_path_lookup=False)
    version = subprocess.check_output(argv, text=True, timeout=5)
    match = re.search(r'^Android Debug Bridge version 1\.0\.(\d+)$', version, re.MULTILINE)
    if not match or int(match[1]) != int(reply[8:], 16):
        raise ValueError('Lab ADB client/server protocol mismatch; ask the lab to align versions')
    verified = argv[0]
    (evidence / 'adb-preflight.log').write_text(f'host:version {reply[8:].decode("ascii")}\n', encoding='utf-8')
    return {**os.environ, 'ADB_SERVER_SOCKET': spec, 'AEGIS_ANDROID_ADB': verified,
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
    return git(checkout, 'rev-parse', 'HEAD', 'HEAD^{tree}').splitlines() == [commit, tree]


def archive_android_candidate_outputs(out, tracking):
    previous_outputs = [path for path in out.iterdir() if path != tracking]
    if not previous_outputs:
        return None
    retained = sorted(tracking.glob('previous-build-*'))
    if retained:
        raise ValueError(f'Move the retained Android candidate build archive before rebuilding: {retained[0]}')
    archive = Path(tempfile.mkdtemp(dir=tracking, prefix='previous-build-'))
    for path in previous_outputs:
        path.replace(archive / path.name)
    return archive


@contextmanager
def candidate_checkout_lock(lock, android, source=None):
    signals = (signal.SIGHUP, signal.SIGINT, signal.SIGTERM) if android and sys.platform == 'linux' else ()
    pending = None
    active = False
    owned = False
    descriptor = None

    def cancel(signum, _frame):
        nonlocal pending
        pending = signum
        if active:
            raise InterruptedError(f'Candidate checkout verification interrupted by signal {signum}')

    previous = {sig: signal.signal(sig, cancel) for sig in signals}
    try:
        lock.mkdir()
        owned = True
        active = True
        if pending is not None:
            raise InterruptedError(f'Candidate checkout acquisition interrupted by signal {pending}')
        if source is not None:
            import fcntl
            descriptor = os.open(source, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise ValueError(f'Another Chromium operation holds the source directory: {source}') from error
        yield
    finally:
        active = False
        try:
            if descriptor is not None:
                os.close(descriptor)
            if owned:
                lock.rmdir()
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)


def build(name, evidence):
    evidence.mkdir(parents=True, exist_ok=True)
    run_id = f"{os.environ.get('GITHUB_RUN_ID', 'local')}-{os.environ.get('GITHUB_RUN_ATTEMPT', '1')}"
    result = {'platform': name, 'runId': run_id, 'startedAt': now(), 'status': 'preflight',
              'productCommit': os.environ.get('GITHUB_SHA'), 'releaseReady': False, 'installed': False, 'runtimeAcceptance': 'pending'}
    state = evidence / 'result.json'
    write_json(state, result)
    try:
        config_path = os.environ.get('AEGIS_CI_CONFIG')
        if not config_path:
            raise ValueError('缺少构建机环境 AEGIS_CI_CONFIG，参见接入文档')
        config = json.loads(Path(config_path).read_text(encoding='utf-8'))
        if product_status(ROOT):
            raise ValueError('产品仓库存在未提交改动，不能绑定发行基线')
        product_commit = git(ROOT, 'rev-parse', 'HEAD')
        if os.environ.get('GITHUB_SHA', product_commit) != product_commit:
            raise ValueError('运行提交与产品仓库不一致')
        features, feature_hash = contract.load(BROWSER, enforce_history=True)
        if name == 'android':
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
        src = Path(config['sourceRoot']).resolve(strict=True)
        sync_root = android_sync_root(src) if name == 'android' else src.parent
        if not (src / 'BUILD.gn').is_file() or not (sync_root / '.gclient').is_file():
            raise ValueError('需要独立、已同步依赖的 Chromium 候选源码')
        report = json.loads((evidence / 'upstream/latest.json').read_text())
        minimum = max(30, int(config.get('minFreeGiB', 100)))
        if shutil.disk_usage(src).free < minimum * 1024**3:
            raise ValueError('可用空间不足；不会自动清理源码、缓存或旧产物')
        out = src / 'out' / out_name
        if name == 'android':
            require_android_candidate_paths(out)
        if (out / '.aegis/build.lock').exists():
            raise ValueError('本地构建仍占用固定输出目录，禁止并行编译')
        lock = sync_root / '.aegis-ci-lock'
        run_command = run
        supervisor = None
        if name == 'android':
            supervisor = git(BROWSER, 'show', f'{product_commit}:apps/browser/scripts/build_processes.py')
            run_command = partial(run, supervisor=supervisor)
        with candidate_checkout_lock(lock, name == 'android', src if name == 'android' else None):
            if name == 'android':
                require_android_v8_checkout(src)
            inputs = committed_android_inputs(BROWSER, product_commit) if name == 'android' else nullcontext()
            with inputs as platform_inputs:
                pin, patches = candidate_pin(name, report, inputs=platform_inputs)
                if name == 'android':
                    result['androidSyncHostCpu'] = android_sync_architecture(src, pin['commit'])
                apply_if_base(src, pin['commit'], patches, evidence / 'chromium-patches.log', supervisor)
                source_tree = verify_tree(src, pin['commit'], patches)
                v8_base = git(src, 'rev-parse', pin['commit'] + ':v8')
                apply_if_base(src / 'v8', v8_base, patches / 'v8', evidence / 'v8-patches.log', supervisor)
                v8_tree = verify_tree(src / 'v8', v8_base, patches / 'v8')
            source_head = git(src, 'rev-parse', 'HEAD')
            v8_head = git(src / 'v8', 'rev-parse', 'HEAD')
            source_states = ((src, source_head, source_tree), (src / 'v8', v8_head, v8_tree))
            if name == 'android':
                dependencies_digest = android_dependency_digest(src, BROWSER, product_commit)
                result['androidDependenciesSha256'] = dependencies_digest
            out.mkdir(parents=True, exist_ok=True)
            tracking = out / '.aegis-ci'
            tracking.mkdir(exist_ok=True)
            counter = tracking / 'build-number.json'
            previous = json.loads(counter.read_text())['number'] if counter.exists() else 0
            if name == 'android':
                old_counter = out.parent / 'AegisAndroid/.aegis-ci/build-number.json'
                if old_counter.exists():
                    previous = max(previous, json.loads(old_counter.read_text())['number'])
            app_info = out / 'Aegis Browser.app/Contents/Info.plist'
            if name == 'mac' and app_info.exists():
                built = plistlib.loads(app_info.read_bytes()).get('AegisProductVersion', '')
                if re.fullmatch(r'\d+\.\d+\.\d+\.\d+', built):
                    previous = max(previous, int(built.rsplit('.', 1)[1]))
            version_inputs = {}
            if name == 'android':
                committed_template = git(ROOT, 'show', f'{product_commit}:apps/browser/args/{args_name}', binary=True)
                version_inputs['android_args'] = committed_template.decode('utf-8')
            version, number = contract.validate_version(src, BROWSER, previous, enforce_history=True, **version_inputs)
            if name == 'android':
                require_android_candidate_paths(out)
                archive = archive_android_candidate_outputs(out, tracking)
                if archive:
                    result['previousBuildArchive'] = str(archive)
            write_json(counter, {'number': number, 'version': version, 'runId': run_id})
            result.update(chromium=pin, sourceHead=source_head, sourceTree=source_tree,
                          v8Head=v8_head, v8Tree=v8_tree, productVersion=version, status='building')
            write_json(state, result)
            baseline = {'productCommit': product_commit, 'productVersion': version,
                        'sourceTree': source_tree, 'v8Tree': v8_tree,
                        'featureContractSha256': feature_hash, 'features': features['features']}
            if name == 'android':
                baseline['androidDependenciesSha256'] = dependencies_digest
            write_json(evidence / 'feature-baseline.json', baseline)
            args_file = out / 'args.gn'
            old_args = args_file.read_bytes() if name != 'android' and args_file.exists() else None
            try:
                template = BROWSER / 'args' / args_name
                if name == 'android':
                    template = evidence / 'gn-profile-input.gn'
                    replace_file(template, committed_template)
                    profile_script = evidence / 'android-build-profile.sh'
                    replace_file(profile_script, git(ROOT, 'show',
                                 f'{product_commit}:apps/browser/scripts/android-build-profile.sh', binary=True))
                    template_result = evidence / 'gn-profile-args.gn'
                    run_command(['bash', profile_script, '--default-args', template, host_arch], src,
                        evidence / 'gn-profile-template.log', src, minimum, stdout_path=template_result)
                    gn_args = template_result.read_text()
                else:
                    gn_args = template.read_text()
                gn_args = re.sub(r'^use_siso\s*=.*$', '', gn_args, flags=re.M)
                expected_args = gn_args + '\nuse_siso = false\nv8_enable_memory_corruption_api = false\n'
                if name == 'android':
                    replace_file(args_file, expected_args.encode('utf-8'))
                else:
                    args_file.write_text(expected_args, encoding='utf-8')
                gn = src / 'buildtools' / {'mac': 'mac', 'windows': 'win', 'android': 'linux64'}[name] / ('gn.exe' if name == 'windows' else 'gn')
                ninja = src / 'third_party/ninja' / ('ninja.exe' if name == 'windows' else 'ninja')
                targets = ['chrome', 'aegis_agent_core_unittests', 'aegis_github_update_unittests']
                if name == 'windows':
                    targets.append('mini_installer')
                if name == 'android':
                    targets = ['chrome_public_apk', 'aegis_agent_core_unittests']
                run_command([gn, 'gen', out, '--check'], src, evidence / 'gn.log', src, minimum)
                if name == 'android':
                    run_command(['bash', profile_script, '--verify', out, 'default', gn],
                        src, evidence / 'gn-profile.log', src, minimum)
                    require_android_candidate_paths(out)
                    apk = out / 'apks/ChromePublic.apk'
                run_command([ninja, '-C', out, '-j', str(max(1, int(config.get('jobs', 6)))), *targets], src, evidence / 'build.log', src, minimum)
                if name == 'android':
                    require_android_candidate_paths(out)
                    if args_file.read_text(encoding='utf-8') != expected_args:
                        raise ValueError('Android candidate GN arguments changed during compilation')
                    run_command(['bash', profile_script, '--verify', out, 'default', gn],
                        src, evidence / 'gn-profile-after.log', src, minimum)
                    if android_dependency_digest(src, BROWSER, product_commit) != dependencies_digest:
                        raise ValueError('Android Git dependencies changed during compilation')
                    if not all(checkout_matches(*state) for state in source_states):
                        raise ValueError('Android Chromium or V8 source changed during compilation')
                    if git(ROOT, 'rev-parse', 'HEAD') != product_commit or product_status(ROOT):
                        raise ValueError('Android product checkout changed during compilation')
                    if not apk.is_file():
                        raise ValueError(f'Android candidate build did not produce an APK: {apk}')
                result['build'] = 'passed'
                if name != 'android':
                    for target in targets[1:3]:
                        binary = out / (target + ('.exe' if name == 'windows' else ''))
                        run_command([binary, '--test-launcher-jobs=2', '--test-launcher-print-test-stdio=always'], src, evidence / (target + '.log'), src, minimum)
                    result['nativeTests'] = 'passed'
                else:
                    result['nativeTests'] = 'pending_device_execution'
                artifact = evidence / ('candidate.zip' if name == 'mac' else 'candidate.exe' if name == 'windows' else 'candidate.apk')
                if name == 'mac':
                    app = out / 'Aegis Browser.app'
                    run_command(['bash', BROWSER / 'scripts/sign-chromium-app.sh', app, out], src, evidence / 'gcsa-sign.log', src, minimum)
                    run_command(['ditto', '-c', '-k', '--sequesterRsrc', '--keepParent', app, artifact], src, evidence / 'package.log', src, minimum)
                else:
                    built = out / ('mini_installer.exe' if name == 'windows' else 'apks/ChromePublic.apk')
                    if name == 'android':
                        require_android_candidate_paths(out)
                    shutil.copy2(built, artifact)
                result.update(artifact=artifact.name, artifactSha256=sha256(artifact), status='runtime_pending')
                write_json(state, result)
                acceptance = config.get('acceptanceCommand')
                if not isinstance(acceptance, list) or not acceptance or not all(isinstance(x, str) for x in acceptance):
                    raise ValueError('候选包已生成，但未配置真实运行验收命令，不能标记通过')
                acceptance = command_argv(acceptance, allow_path_lookup=False)
                acceptance_env = check_lab_adb(config, evidence) if name == 'android' else None
                receipt = evidence / 'acceptance.json'
                run_command([*acceptance, '--artifact', artifact, '--source', src, '--out', out, '--evidence', evidence,
                     '--receipt', receipt, '--run-id', run_id,
                     '--baseline', evidence / 'feature-baseline.json'], src, evidence / 'acceptance.log', src, minimum,
                    allow_path_lookup=False, env=acceptance_env)
                if receipt.is_symlink():
                    raise ValueError('验收回执必须是本次证据目录内的普通文件')
                accepted = json.loads(receipt.read_text())
                validate_receipt(accepted, result['artifactSha256'], run_id, baseline.get('androidDependenciesSha256'))
                for key in ('productCommit', 'productVersion', 'sourceTree', 'v8Tree'):
                    if accepted.get(key) != baseline[key]:
                        raise ValueError('验收记录的源码或产品基线不一致：' + key)
                if git(ROOT, 'rev-parse', 'HEAD') != product_commit or product_status(ROOT):
                    raise ValueError('验收期间产品提交或文件发生变化')
                for checkout, commit, tree in source_states:
                    if (not checkout_matches(checkout, commit, tree)
                            or git(checkout, 'status', '--porcelain', '--ignore-submodules=all')):
                        raise ValueError('验收期间Chromium或V8源码发生变化')
                if name == 'android' and android_dependency_digest(src, BROWSER, product_commit) != dependencies_digest:
                    raise ValueError('Android Git dependencies changed during runtime acceptance')
                verify_uploadable_evidence(accepted, evidence)
                contract.validate_features(accepted, features, feature_hash,
                    {'mac': 'mac-arm64', 'windows': 'win-x64', 'android': 'android-arm64'}[name], evidence)
                verify_accepted_artifact(artifact, result['artifactSha256'])
                result.update(status='candidate_validated', nativeTests='passed', runtimeAcceptance='passed')
            finally:
                if name != 'android':
                    if old_args is None:
                        args_file.unlink(missing_ok=True)
                    else:
                        args_file.write_bytes(old_args)
    except Exception as error:
        result.update(status='failed', error=str(error))
        raise
    finally:
        result['finishedAt'] = now()
        write_json(state, result)


def summary(evidence):
    lines = ['# Chromium 候选证据', '']
    upstream = evidence / 'upstream/latest.json'
    if upstream.exists():
        report = json.loads(upstream.read_text())
        lines += [f"官方采集：{report.get('status')}；错误：{len(report.get('errors', []))}", '']
        for name, pin in report.get('candidates', {}).items():
            lines.append(f"- {name}：{pin['version']}（{pin['commit']}）")
        if report.get('securityAssessment') == 'not-performed' or 'unresolvedExploited' not in report:
            lines.append('- 尚未核验已遭利用漏洞的公告与候选版本的对应关系。')
        for entry in report.get('unresolvedExploited', []):
            lines.append('- 尚未验证安装修复：' + ', '.join(entry['cves']))
    state = evidence / 'result.json'
    if state.exists():
        result = json.loads(state.read_text())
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
    parser.add_argument('command', choices=['build', 'summary', 'verify-upload'])
    parser.add_argument('--platform', choices=PLATFORMS)
    parser.add_argument('--evidence', type=Path, required=True)
    options = parser.parse_args()
    if options.command == 'build':
        if not options.platform:
            parser.error('build 需要 --platform')
        build(options.platform, options.evidence.resolve())
    elif options.command == 'verify-upload':
        verify_candidate_upload_tree(Path(os.environ['GITHUB_WORKSPACE']), options.evidence)
    else:
        summary(options.evidence.resolve())


if __name__ == '__main__':
    main()
