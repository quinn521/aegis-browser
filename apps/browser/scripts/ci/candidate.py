#!/usr/bin/env python3
"""专用构建机的三平台候选流程；失败保留源码、产物及日志。"""
import argparse
import datetime as dt
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import platform
import plistlib
import re
import shutil
import stat
import subprocess
import sys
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


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + '.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    temporary.replace(path)


def sha256(path):
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def android_tools_digest(src):
    src = src.resolve()
    inputs = (
        'build/config/gclient_args.gni',
        'build/util/LASTCHANGE',
        'build/util/LASTCHANGE.committime',
        'build/util/MINIBRANCH',
        'gpu/config/gpu_lists_version.h',
        'gpu/webgpu/dawn_commit_hash.h',
        'skia/ext/skia_commit_hash.h',
        'build/linux/debian_bullseye_amd64-sysroot',
        'buildtools/linux64/gn',
        'third_party/ninja/ninja',
        'third_party/llvm-build/Release+Asserts/bin',
        'third_party/llvm-build/Release+Asserts/lib',
        'third_party/llvm-libclang',
        'third_party/rust-toolchain/bin',
        'third_party/rust-toolchain/lib',
        'third_party/android_build_tools',
        'third_party/android_deps/cipd',
        'third_party/androidx/cipd',
        'third_party/android_system_sdk/cipd',
        'third_party/r8/cipd',
        'third_party/turbine/cipd',
        'third_party/kotlinc/current',
        'third_party/android_sdk/public/build-tools',
        'third_party/android_sdk/public/platforms',
        'third_party/android_toolchain/ndk/source.properties',
        'third_party/android_toolchain/ndk/toolchains/llvm/prebuilt/linux-x86_64/bin',
        'third_party/android_toolchain/ndk/toolchains/llvm/prebuilt/linux-x86_64/sysroot',
        'third_party/jdk/current/bin',
        'third_party/jdk/current/lib',
        'third_party/jdk/linux-amd64/bin',
        'third_party/jdk/linux-amd64/lib',
        'third_party/node/linux',
        'third_party/node/node_modules',
        'third_party/typescript/linux-amd64/src',
        'third_party/cpython3/linux-amd64',
        'third_party/cpython3/host',
        'third_party/gperf/cipd',
    )
    snapshot = {}
    digests = {}

    def record(path, ancestors):
        relative = path.relative_to(src).as_posix()
        link = os.readlink(path) if path.is_symlink() else None
        if link is not None:
            snapshot[relative] = [link]
        if path.is_dir():
            resolved = path.resolve(strict=True)
            if resolved in ancestors or not resolved.is_relative_to(src):
                raise ValueError(f'Android tool directory link loops or escapes the checkout: {path}')
            for child in path.iterdir():
                record(child, ancestors | {resolved})
        elif path.is_file():
            resolved = path.resolve(strict=True)
            if not resolved.is_relative_to(src):
                # enable-android-gclient.sh can link the explicitly provisioned host gperf.
                if relative != 'third_party/gperf/cipd/bin/gperf' or str(resolved) != system_tool('gperf'):
                    raise ValueError(f'Android tool file link escapes the checkout: {path}')
            if resolved not in digests:
                digests[resolved] = sha256(resolved)
            snapshot[relative] = [link, stat.S_IMODE(resolved.stat().st_mode), digests[resolved]]

    for name in inputs:
        record(src / name, set())
    return hashlib.sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest()


def require_android_candidate_paths(out):
    tracking = out / '.aegis-ci'
    for path in (out.parent, out, out / 'args.gn', tracking, tracking / 'build-number.json',
                 tracking / 'build-number.json.tmp', out / 'apks'):
        if path.is_symlink():
            raise ValueError(f'Android candidate output must not use symlinks: {path}')


def require_android_candidate_apk(out):
    apk = out / 'apks/ChromePublic.apk'
    signature = apk.with_suffix('.apk.idsig')
    if apk.parent.is_symlink() or apk.is_symlink() or not apk.is_file():
        raise ValueError(f'Android candidate build did not produce a real APK: {apk}')
    if signature.is_symlink() or (signature.exists() and not signature.is_file()):
        raise ValueError(f'Android candidate produced an invalid APK signature path: {signature}')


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
    output = subprocess.check_output([git_executable(), '-C', str(src), *args],  # nosec B603
                                     env=env, text=not binary, shell=False)
    return output if binary else output.strip()


def git_records(src, *args, env):
    argv = [git_executable(), '-C', str(src), *args]
    # Only literal Git commands that produce NUL-terminated records reach this helper.
    # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit.dangerous-subprocess-use-audit
    with subprocess.Popen(argv, stdout=subprocess.PIPE, env=env, shell=False) as process:  # nosec B603
        remainder = b''
        for chunk in iter(lambda: process.stdout.read(64 * 1024), b''):
            records = (remainder + chunk).split(b'\0')
            remainder = records.pop()
            yield from records
        if process.wait():
            raise subprocess.CalledProcessError(process.returncode, argv)
        if remainder:
            raise ValueError('Git output contains an unterminated record')


def product_status(root):
    # 工作流先下载当次证据；只排除此固定输出目录，不能排除构建输入。
    if git(root, 'ls-files', '--', 'ci-evidence'):
        raise ValueError('ci-evidence不得包含已跟踪的产品文件')
    return git(root, 'status', '--porcelain', '--', '.', ':(exclude)ci-evidence')


def require_visible_android_product_inputs(root):
    for entry in git(root, 'ls-files', '-vz').split('\0'):
        if entry and (entry[0] == 'S' or entry[0].islower()):
            raise ValueError(f'Android product source has an index-hidden path: {entry[2:]}')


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


def apply_if_base(src, base, patches, log):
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
            result = subprocess.run([git_executable(), '-C', str(src), '-c', 'user.name=Aegis CI',  # nosec B603
                '-c', 'user.email=aegis-ci@users.noreply.github.com', 'am', '--3way', str(patches / name)],
                stdout=output, stderr=subprocess.STDOUT, shell=False)
            if result.returncode:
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


def android_dependency_digest(src, browser):
    excludes = browser / 'config/source-identity-excludes'
    offline = dict(os.environ, GIT_NO_LAZY_FETCH='1')
    populated = {}

    def verify_checkout(checkout, excluded=None):
        absent = set()
        gitlinks = [os.fsdecode(row) for row in git_records(checkout, 'ls-tree', '-rz', 'HEAD', env=offline)
                    if row.startswith(b'160000 ')]
        for record in gitlinks:
            metadata, relative = record.split('\t', 1)
            if relative == excluded:
                continue
            dependency = checkout / relative
            if dependency.is_symlink() or dependency.resolve() != dependency:
                raise ValueError(f'Android Git dependency must use its real checkout path: {dependency}')
            if not dependency.exists():
                # gclient omits repositories for unused platforms and configurations.
                absent.add(relative)
                continue
            if dependency.is_dir() and not any(dependency.iterdir()):
                continue
            expected = metadata.split()[2]
            if not (dependency / '.git').exists():
                # Chromium's DEPS uses a Windows-only gitlink with a separate Linux CIPD child.
                cipd = dependency / 'cipd'
                if (checkout == src and relative == 'third_party/gperf' and cipd.is_dir()
                        and not cipd.is_symlink() and tuple(dependency.iterdir()) == (cipd,)):
                    continue
                raise ValueError(f'Android Git dependency is populated without a Git checkout: {dependency}')
            identity = git(dependency, 'rev-parse', '--show-toplevel', 'HEAD', env=offline).splitlines()
            if identity != [str(dependency), expected]:
                raise ValueError(f'Android Git dependencies differ from the pinned checkout: {dependency}')
            populated[dependency.relative_to(src).as_posix()] = expected
            verify_checkout(dependency)
        paths = ('.', f':(exclude){excluded}') if excluded else ('.',)
        # Each populated gitlink was verified in its own checkout, even if its parent index hides it.
        status = git(checkout, '-c', f'core.excludesFile={excludes}', 'status', '--porcelain=v2',
                     '-z', '--untracked-files=all', '--ignore-submodules=dirty', '--', *paths, env=offline)
        drift = [entry for entry in status.split('\0') if entry and not (
            entry.startswith('1 .D ') and entry.split(' ', 8)[8] in absent)]
        if drift:
            raise ValueError(f'Android source or Git dependencies differ from the pinned checkout: {checkout}\n'
                             + '\n'.join(drift))
        # Parent index flags are safe for gitlinks only after verifying the checkout above.
        hidden = [os.fsdecode(row) for row in git_records(checkout, 'ls-files', '-vsz', env=offline)
                  if row[:1] == b'S' or row[:1].islower()]
        for entry in hidden:
            metadata, relative = entry.split('\t', 1)
            _, mode, oid, _ = metadata.split()
            if mode == '160000':
                continue
            path = checkout / relative
            expected = git(checkout, 'cat-file', 'blob', oid, env=offline, binary=True)
            if mode == '120000' and path.is_symlink():
                actual = os.fsencode(os.readlink(path))
            elif mode in ('100644', '100755') and path.is_file() and path.resolve() == path:
                if bool(path.stat().st_mode & stat.S_IXUSR) != (mode == '100755'):
                    raise ValueError(f'Android tracked build input has a different executable mode: {path}')
                actual = path.read_bytes()
            else:
                raise ValueError(f'Android tracked build input has an unexpected file type or is missing: {path}')
            if actual == expected:
                continue
            # fetch-chromium.sh permits exactly this gperf host-tool substitution on Linux ARM64.
            if (checkout == src and relative == 'DEPS' and b'infra/3pp/tools/gperf/${{platform}}' in expected
                    and actual == expected.replace(b'infra/3pp/tools/gperf/${{platform}}',
                                                   b'infra/3pp/tools/gperf/linux-amd64', 1)):
                populated[relative] = hashlib.sha256(actual).hexdigest()
                continue
            raise ValueError(f'Android tracked build input hidden by an index flag differs: {path}')

    # V8 has its own patched tree; use that tree's gitlinks instead of Chromium's V8 revision.
    verify_checkout(src, excluded='v8')
    verify_checkout(src / 'v8')
    return hashlib.sha256(json.dumps(populated, sort_keys=True).encode()).hexdigest()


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


def candidate_pin(name, report, browser=BROWSER):
    pin, patch_dir = read_candidate_pin(name, browser)
    if report.get('errors') or report.get('status') != 'checked':
        raise ValueError('官方核查不完整，禁止解释为无更新')
    official = report['candidates'][PLATFORMS[name][0]]
    if any(pin[k] != official[k] for k in ('version', 'commit')):
        raise ValueError(f"{name} 候选尚未适配官方 {official['version']}，不能拿 {pin['version']} 冒充升级")
    if not re.fullmatch('[0-9a-f]{40}', pin['commit']):
        raise ValueError('无效的 Chromium 提交')
    return pin, patch_dir


def validate_receipt(receipt, artifact_hash, run_id):
    if receipt.get('runId') != run_id or receipt.get('artifactSha256') != artifact_hash:
        raise ValueError('验收记录不是本次产物')
    checks = receipt.get('checks', {})
    if any(checks.get(key) != 'passed' for key in REQUIRED_CHECKS):
        raise ValueError('原生、浏览器运行、Actor 或漏洞回归尚未全部通过')
    if not receipt.get('evidenceFiles'):
        raise ValueError('验收记录缺少实际日志文件')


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


def run(command, cwd, log, source, minimum, *, allow_path_lookup=True, env=None):
    argv = command_argv(command, allow_path_lookup=allow_path_lookup)
    with log.open('w', encoding='utf-8') as stream:
        options = {'creationflags': subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == 'nt' else {'start_new_session': True}
        process = subprocess.Popen(argv, cwd=cwd, env=env, stdout=stream, stderr=subprocess.STDOUT,
                                   shell=False, **options)
        started = time.monotonic()
        while process.poll() is None:
            if shutil.disk_usage(source).free < minimum * 1024**3 or time.monotonic() - started > 23 * 3600:
                if os.name == 'nt':
                    subprocess.run([windows_system_executable('taskkill.exe'), '/PID',
                                    str(process.pid), '/T', '/F'], check=False)
                else:
                    import signal
                    os.killpg(process.pid, signal.SIGTERM)
                    try:
                        process.wait(timeout=15)
                    except subprocess.TimeoutExpired:
                        os.killpg(process.pid, signal.SIGKILL)
                process.wait()
                raise RuntimeError('空间不足或执行超时，已停止并保留全部文件')
            time.sleep(2)
        if process.returncode:
            raise RuntimeError(f'命令退出 {process.returncode}，见 {log.name}')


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
        if name == 'android':
            require_visible_android_product_inputs(ROOT)
        if product_status(ROOT):
            raise ValueError('产品仓库存在未提交改动，不能绑定发行基线')
        product_commit = git(ROOT, 'rev-parse', 'HEAD')
        if os.environ.get('GITHUB_SHA', product_commit) != product_commit:
            raise ValueError('运行提交与产品仓库不一致')
        features, feature_hash = contract.load(BROWSER, enforce_history=True)
        result.update(productCommit=product_commit, featureContractSha256=feature_hash)
        _, host, arch, args_name, out_name = PLATFORMS[name]
        host_arch = platform.machine().lower()
        if name == 'android':
            expected_arch = os.environ.get('AEGIS_ANDROID_CANDIDATE_HOST_ARCH')
            canonical_arch = {'amd64': 'x86_64', 'arm64': 'aarch64'}.get(host_arch, host_arch)
            result.update(hostArchitecture=host_arch, runnerName=os.environ.get('RUNNER_NAME'),
                          runnerArchitecture=os.environ.get('RUNNER_ARCH'), expectedHostArchitecture=expected_arch)
            if expected_arch and canonical_arch != expected_arch:
                raise ValueError(f'Android candidate host architecture is {host_arch}, expected {expected_arch}')
        if platform.system() != host or host_arch not in arch:
            raise ValueError(f'{name} 构建机系统或架构不匹配')
        command_env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1') if name == 'android' else None
        src = Path(config['sourceRoot']).resolve(strict=True)
        if not (src / 'BUILD.gn').is_file() or not (src.parent / '.gclient').is_file():
            raise ValueError('需要独立、已同步依赖的 Chromium 候选源码')
        report = json.loads((evidence / 'upstream/latest.json').read_text())
        pin, patches = candidate_pin(name, report)
        minimum = max(30, int(config.get('minFreeGiB', 100)))
        if shutil.disk_usage(src).free < minimum * 1024**3:
            raise ValueError('可用空间不足；不会自动清理源码、缓存或旧产物')
        out = src / 'out' / out_name
        if (out / '.aegis/build.lock').exists():
            raise ValueError('本地构建仍占用固定输出目录，禁止并行编译')
        lock = src.parent / '.aegis-ci-lock'
        lock.mkdir()  # 已存在时停止，不删除其他运行留下的锁。
        try:
            if name == 'android':
                require_android_candidate_paths(out)
            apply_if_base(src, pin['commit'], patches, evidence / 'chromium-patches.log')
            source_tree = verify_tree(src, pin['commit'], patches)
            v8_base = git(src, 'rev-parse', pin['commit'] + ':v8')
            apply_if_base(src / 'v8', v8_base, patches / 'v8', evidence / 'v8-patches.log')
            v8_tree = verify_tree(src / 'v8', v8_base, patches / 'v8')
            source_head = git(src, 'rev-parse', 'HEAD')
            v8_head = git(src / 'v8', 'rev-parse', 'HEAD') if name == 'android' else None
            checkouts = ((src, source_head, source_tree), (src / 'v8', v8_head, v8_tree))
            if name == 'android':
                dependency_digest = android_dependency_digest(src, BROWSER)
                tools_digest = android_tools_digest(src)
                result.update(v8Head=v8_head, androidDependenciesSha256=dependency_digest,
                              androidBuildToolsSha256=tools_digest)
            out.mkdir(parents=True, exist_ok=True)
            tracking = out / '.aegis-ci'
            tracking.mkdir(exist_ok=True)
            counter = tracking / 'build-number.json'
            counters = [counter]
            if name == 'android':
                # The APK output moved; preserve the version floor from the old output directory.
                counters.append(out.parent / 'AegisAndroid/.aegis-ci/build-number.json')
                counters.extend(out.parent.glob('.aegis-apk-history.AegisAndroid.*/previous/.aegis-ci/build-number.json'))
            previous = max((json.loads(path.read_text())['number'] for path in counters if path.exists()), default=0)
            app_info = out / 'Aegis Browser.app/Contents/Info.plist'
            if name == 'mac' and app_info.exists():
                built = plistlib.loads(app_info.read_bytes()).get('AegisProductVersion', '')
                if re.fullmatch(r'\d+\.\d+\.\d+\.\d+', built):
                    previous = max(previous, int(built.rsplit('.', 1)[1]))
            version, number = contract.validate_version(src, BROWSER, previous, enforce_history=True)
            next_counter = {'number': number, 'version': version, 'runId': run_id}
            if name != 'android':
                write_json(counter, next_counter)
            result.update(chromium=pin, sourceHead=source_head, sourceTree=source_tree,
                          v8Tree=v8_tree, productVersion=version, status='building')
            write_json(state, result)
            baseline = {'productCommit': product_commit, 'productVersion': version,
                        'sourceTree': source_tree, 'v8Tree': v8_tree,
                        'featureContractSha256': feature_hash, 'features': features['features']}
            write_json(evidence / 'feature-baseline.json', baseline)
            args_file = out / 'args.gn'
            old_args = args_file.read_bytes() if args_file.exists() else None
            args_modified = False
            try:
                template = BROWSER / 'args' / args_name
                profile_script = BROWSER / 'scripts/android-build-profile.sh'
                if name == 'android':
                    run(['bash', profile_script, '--validate-template', template], src,
                        evidence / 'gn-profile-template.log', src, minimum)
                gn_args = template.read_text()
                gn_args = re.sub(r'^use_siso\s*=.*$', '', gn_args, flags=re.M)
                if name == 'android' and host_arch in {'aarch64', 'arm64'}:
                    gn_args += '\nhost_cpu = "x64"\n'
                gn_args += '\nuse_siso = false\nv8_enable_memory_corruption_api = false\n'
                if name == 'android':
                    cache_inputs = [product_commit, source_head, v8_head, source_tree, v8_tree,
                                    dependency_digest, tools_digest, host_arch, gn_args]
                    cache_key = hashlib.sha256(json.dumps(cache_inputs).encode()).hexdigest()
                    out = Path(tempfile.mkdtemp(prefix=cache_key + '-', dir=out))
                    args_file = out / 'args.gn'
                    result['outputDirectory'] = out.relative_to(src).as_posix()
                    write_json(state, result)
                args_modified = True
                args_file.write_text(gn_args, encoding='utf-8')
                gn = src / 'buildtools' / {'mac': 'mac', 'windows': 'win', 'android': 'linux64'}[name] / ('gn.exe' if name == 'windows' else 'gn')
                ninja = src / 'third_party/ninja' / ('ninja.exe' if name == 'windows' else 'ninja')
                targets = ['chrome', 'aegis_agent_core_unittests', 'aegis_github_update_unittests']
                if name == 'windows':
                    targets.append('mini_installer')
                if name == 'android':
                    targets = ['chrome_public_apk', 'aegis_agent_core_unittests']
                run([gn, 'gen', out, '--check'], src, evidence / 'gn.log', src, minimum, env=command_env)
                if name == 'android':
                    verified_args = args_file.read_bytes()
                    run(['bash', profile_script, '--verify', out, 'default', gn],
                        src, evidence / 'gn-profile.log', src, minimum, env=command_env)
                    write_json(counter, next_counter)
                run([ninja, '-C', out, '-j', str(max(1, int(config.get('jobs', 6)))), *targets],
                    src, evidence / 'build.log', src, minimum, env=command_env)
                if name == 'android':
                    require_android_candidate_apk(out)
                    if args_file.is_symlink() or not args_file.is_file() or args_file.read_bytes() != verified_args:
                        raise ValueError('Android candidate GN arguments changed during compilation')
                    require_visible_android_product_inputs(ROOT)
                    if git(ROOT, 'rev-parse', 'HEAD') != product_commit or product_status(ROOT):
                        raise ValueError('Android product inputs changed during compilation')
                    for checkout, head, tree in checkouts:
                        if git(checkout, 'rev-parse', 'HEAD', 'HEAD^{tree}').splitlines() != [head, tree]:
                            raise ValueError(f'Android source commit or tree changed during compilation: {checkout}')
                    if android_dependency_digest(src, BROWSER) != dependency_digest:
                        raise ValueError('Android Git dependencies changed during compilation')
                    if android_tools_digest(src) != tools_digest:
                        raise ValueError('Android build tools changed during compilation')
                result['build'] = 'passed'
                if name != 'android':
                    for target in targets[1:3]:
                        binary = out / (target + ('.exe' if name == 'windows' else ''))
                        run([binary, '--test-launcher-jobs=2', '--test-launcher-print-test-stdio=always'], src, evidence / (target + '.log'), src, minimum)
                    result['nativeTests'] = 'passed'
                else:
                    result['nativeTests'] = 'pending_device_execution'
                artifact = evidence / ('candidate.zip' if name == 'mac' else 'candidate.exe' if name == 'windows' else 'candidate.apk')
                if name == 'mac':
                    app = out / 'Aegis Browser.app'
                    run(['bash', BROWSER / 'scripts/sign-chromium-app.sh', app, out], src, evidence / 'gcsa-sign.log', src, minimum)
                    run(['ditto', '-c', '-k', '--sequesterRsrc', '--keepParent', app, artifact], src, evidence / 'package.log', src, minimum)
                else:
                    built = out / ('mini_installer.exe' if name == 'windows' else 'apks/ChromePublic.apk')
                    shutil.copy2(built, artifact)
                result.update(artifact=artifact.name, artifactSha256=sha256(artifact), status='runtime_pending')
                write_json(state, result)
                acceptance = config.get('acceptanceCommand')
                if not isinstance(acceptance, list) or not acceptance or not all(isinstance(x, str) for x in acceptance):
                    raise ValueError('候选包已生成，但未配置真实运行验收命令，不能标记通过')
                acceptance = command_argv(acceptance, allow_path_lookup=False)
                receipt = evidence / 'acceptance.json'
                run([*acceptance, '--artifact', artifact, '--source', src, '--out', out, '--evidence', evidence,
                     '--receipt', receipt, '--run-id', run_id,
                     '--baseline', evidence / 'feature-baseline.json'], src, evidence / 'acceptance.log', src, minimum,
                    allow_path_lookup=False)
                accepted = json.loads(receipt.read_text())
                validate_receipt(accepted, result['artifactSha256'], run_id)
                for key in ('productCommit', 'productVersion', 'sourceTree', 'v8Tree'):
                    if accepted.get(key) != baseline[key]:
                        raise ValueError('验收记录的源码或产品基线不一致：' + key)
                contract.validate_features(accepted, features, feature_hash,
                    {'mac': 'mac-arm64', 'windows': 'win-x64', 'android': 'android-arm64'}[name], evidence)
                for item in accepted['evidenceFiles']:
                    path = (evidence / item).resolve()
                    if not path.is_relative_to(evidence.resolve()) or not path.is_file() or not path.stat().st_size:
                        raise ValueError('验收日志缺失或超出本次证据目录')
                if git(ROOT, 'rev-parse', 'HEAD') != product_commit or product_status(ROOT):
                    raise ValueError('验收期间产品提交或文件发生变化')
                if name == 'android':
                    require_visible_android_product_inputs(ROOT)
                for checkout, head, tree in checkouts:
                    if (git(checkout, 'rev-parse', 'HEAD^{tree}') != tree
                            or (name == 'android' and git(checkout, 'rev-parse', 'HEAD') != head)
                            or git(checkout, 'status', '--porcelain', '--ignore-submodules=all')):
                        raise ValueError('验收期间Chromium或V8源码发生变化')
                if name == 'android' and android_dependency_digest(src, BROWSER) != dependency_digest:
                    raise ValueError('Android Git dependencies changed during acceptance')
                result.update(status='candidate_validated', nativeTests='passed', runtimeAcceptance='passed')
            finally:
                if args_modified and name != 'android':
                    if old_args is None:
                        args_file.unlink(missing_ok=True)
                    else:
                        args_file.write_bytes(old_args)
        finally:
            lock.rmdir()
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
        for entry in report.get('unresolvedExploited', []):
            lines.append('- 尚未验证安装修复：' + ', '.join(entry['cves']))
    state = evidence / 'result.json'
    if state.exists():
        result = json.loads(state.read_text())
        lines += ['', f"平台：{result['platform']}；阶段：{result['status']}",
                  f"实际运行验收：{result['runtimeAcceptance']}；正式发布：未执行。"]
        if result.get('error'):
            lines.append('失败原因：' + result['error'])
    text = '\n'.join(lines) + '\n'
    evidence.mkdir(parents=True, exist_ok=True)
    (evidence / 'summary.md').write_text(text, encoding='utf-8')
    if os.environ.get('GITHUB_STEP_SUMMARY'):
        with open(os.environ['GITHUB_STEP_SUMMARY'], 'a', encoding='utf-8') as output:
            output.write(text)
    print(text)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['build', 'summary'])
    parser.add_argument('--platform', choices=PLATFORMS)
    parser.add_argument('--evidence', type=Path, required=True)
    options = parser.parse_args()
    if options.command == 'build':
        if not options.platform:
            parser.error('build 需要 --platform')
        build(options.platform, options.evidence.resolve())
    else:
        summary(options.evidence.resolve())


if __name__ == '__main__':
    main()
