#!/usr/bin/env python3
"""为本机 Chromium 构建及受控发行构建选择同一张 GCSA Developer ID。"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import runpy
import subprocess
import sys
import tempfile

BROWSER = Path(__file__).resolve().parents[1]
RELEASE = BROWSER.parents[1] / 'scripts/release'
LICENSES = BROWSER.parents[1] / 'scripts/licenses'
if str(LICENSES) not in sys.path:
    sys.path.insert(0, str(LICENSES))
import third_party_notices as notices
DMG = runpy.run_path(str(RELEASE / 'macos-dmg.py'))
CERT = DMG['SIGNING']
CODESIGN = os.environ.get('CODESIGN') or '/usr/bin/codesign'
BUNDLE_SUFFIXES = ('.app', '.framework', '.xpc', '.appex', '.plugin')
KNOWN_HELPERS = {'chrome_crashpad_handler', 'app_mode_loader', 'web_app_shortcut_copier'}


def xray_source_sha():
    override = os.environ.get('AEGIS_OWNED_CORE_LOCK_FOR_TEST', '')
    lock_path = Path(override) if override else (notices.ROOT / notices.MAC_CORE_LOCK)
    return json.loads(lock_path.read_bytes())['artifact']['sha256']


def verify_xray_helpers(app, requirement, *, mode):
    helpers = notices.discover_framework_xray_helpers(app)
    if not helpers:
        return [], None
    source_sha = xray_source_sha()
    cs_bin = os.path.abspath(CODESIGN)
    if mode == 'pre-sign':
        requirements = ((requirement,) if requirement == notices.MAC_CORE_DEFAULT_BUILD_REQUIREMENT
                        else (requirement, notices.MAC_CORE_DEFAULT_BUILD_REQUIREMENT))
        require_manifest = False
    elif mode == 'require-manifest':
        requirements = (requirement,)
        require_manifest = True
    else:
        raise ValueError(f'Unsupported helper verification mode: {mode}')
    def verifier(version_dir, binary):
        notices.verify_framework_xray_codesign(version_dir, binary, requirements, codesign_bin=cs_bin)
    for version_dir, binary, manifest_path in helpers:
        notices.verify_framework_xray_helper(
            version_dir, binary, manifest_path, source_sha,
            allow_signed=True, require_manifest=require_manifest,
            signed_provenance_verifier=verifier,
        )
    return helpers, source_sha


def execute_app_sign_commands(commands, requirement, helpers, source_sha):
    by_binary = {binary.resolve(): version_dir for version_dir, binary, _ in helpers}
    sealed = {}
    cs_bin = os.path.abspath(CODESIGN)
    for command in commands:
        target = Path(command[-1])
        if (by_binary and '--force' in command and target.name.endswith('.framework')
                and not target.is_symlink() and target.exists()):
            resolved_fw = target.resolve()
            for resolved_bin, version_dir in by_binary.items():
                if (os.path.commonpath([str(resolved_fw), str(version_dir.resolve())]) == str(resolved_fw)
                        and resolved_bin not in sealed):
                    raise ValueError('包内 Xray 辅助程序必须在所属 Framework 之前签名并封存清单')
        subprocess.run(command, check=True)
        if by_binary and '--force' in command and not target.is_symlink() and target.exists():
            resolved_target = target.resolve()
            version_dir = by_binary.get(resolved_target)
            if version_dir is not None:
                if resolved_target in sealed:
                    raise ValueError('包内 Xray 辅助程序不得重复签名')
                notices.seal_framework_xray_manifest(version_dir, source_sha)
                sealed[resolved_target] = hashlib.sha256(resolved_target.read_bytes()).hexdigest()
    if by_binary:
        if set(sealed) != set(by_binary):
            raise ValueError('所有包内 Xray 辅助程序都必须完成签名与清单封存')
        for version_dir, binary, manifest_path in helpers:
            expected_sha = sealed[binary.resolve()]
            if hashlib.sha256(binary.read_bytes()).hexdigest() != expected_sha:
                raise ValueError('包内 Xray 辅助程序在封存清单后被修改')
            notices.verify_framework_xray_helper(
                version_dir, binary, manifest_path, source_sha,
                allow_signed=True, require_manifest=True,
                signed_provenance_verifier=lambda vd, b: notices.verify_framework_xray_codesign(
                    vd, b, (requirement,), codesign_bin=cs_bin),
            )


def nested_sign_targets(bundle):
    targets = []
    root = bundle.resolve()
    for dirpath, dirnames, filenames in os.walk(bundle, followlinks=False):
        current = Path(dirpath)
        kept = []
        for entry in dirnames:
            path = current / entry
            if path.is_symlink():
                continue
            kept.append(entry)
            if entry.endswith(BUNDLE_SUFFIXES) and path.resolve() != root:
                targets.append(path)
        dirnames[:] = kept
        for entry in filenames:
            path = current / entry
            if path.is_symlink() or not path.is_file():
                continue
            if DMG['is_macho'](path) or (current.name == 'Helpers' and entry in KNOWN_HELPERS and os.access(path, os.X_OK)):
                targets.append(path)
    targets.sort(key=lambda path: (-len(path.parts), str(path)))
    targets.append(bundle)
    return targets


def developer_id(fingerprint):
    if os.environ.get('AEGIS_MACOS_PACKAGE_AFTER_BUILD') == '1':
        if os.environ.get('MACOS_SIGNING_MODE', 'developer-id') != 'developer-id' or not fingerprint:
            raise ValueError('发行构建需要已核验的 Developer ID 指纹')
        if fingerprint != CERT['build_fingerprint'](os.environ):
            raise ValueError('Developer ID 与发行作业的签名指纹不符')
        return Path(os.environ['AEGIS_MACOS_SIGNING_KEYCHAIN']), os.environ['AEGIS_MACOS_DEVELOPER_ID'], fingerprint
    if fingerprint:
        raise ValueError('仅正式打包可指定 Developer ID 指纹')
    keychain = Path.home() / 'Library/Keychains/login.keychain-db'
    fingerprint, identity = CERT['keychain_identity'](keychain, os.environ, subprocess.check_output)
    return keychain, identity, fingerprint


def verify(path, requirement, runtime=True, entitlements=None):
    result = subprocess.run([CODESIGN, '--verify', '--deep', '--strict', '--test-requirement',
                             requirement, str(path)], capture_output=True)
    if result.returncode or not runtime:
        return result.returncode == 0
    # 严格验签本身无法区分临时时间、受信时间戳或启用 JIT 的辅助进程。
    details = subprocess.run([CODESIGN, '--display', '--verbose=4', str(path)], capture_output=True)
    if (details.returncode or not re.search(rb'flags=0x[0-9a-fA-F]+\([^)]*\bruntime\b', details.stderr)
            or not re.search(rb'^Timestamp=.+', details.stderr, re.M)):
        return False
    if entitlements:
        expected = plistlib.loads(Path(entitlements).read_bytes())
        if not expected:
            return True
        signed = subprocess.run([CODESIGN, '--display', '--entitlements', '-', '--xml', str(path)],
                                capture_output=True)
        if signed.returncode:
            return False
        try:
            actual = plistlib.loads(signed.stdout)
        except ValueError:
            return False
        if not isinstance(actual, dict) or any(actual.get(k) != v for k, v in expected.items()):
            return False
    return True


def sign_isolated(app, parent, siblings, args_gn, fingerprint):
    identity = os.environ.get('AEGIS_MACOS_LOCAL_SIGNING_IDENTITY', '')
    team = os.environ.get('AEGIS_MACOS_LOCAL_SIGNING_TEAM', '')
    if (os.environ.get('AEGIS_MACOS_PACKAGE_AFTER_BUILD') == '1' or fingerprint or app.parent != parent
            or not re.fullmatch('[0-9a-fA-F]{40}', identity) or not re.fullmatch('[A-Z0-9]{10}', team)
            or re.findall(r'^\s*is_official_build\s*=\s*(\w+)\s*$', args_gn, re.M) != ['false']):
        raise ValueError('独立验收需要明确的开发证书、团队和关闭 official build 的本机输出目录')
    requirement = f'=anchor apple generic and certificate leaf = H"{identity}" and certificate leaf[subject.OU] = "{team}"'
    app_needs_resign = not verify(app, requirement, runtime=False)
    if not app_needs_resign:
        try:
            verify_xray_helpers(app, requirement, mode='require-manifest')
        except (ValueError, OSError, KeyError):
            app_needs_resign = True
    helpers, source_sha = (verify_xray_helpers(app, requirement, mode='pre-sign') if app_needs_resign else ([], None))
    for path in siblings:
        if not verify(path, requirement, runtime=False):
            cmds = [[CODESIGN, '--force', '--sign', identity, '--timestamp=none', str(t)] for t in nested_sign_targets(path)]
            execute_app_sign_commands(cmds, requirement, [], None)
            if not verify(path, requirement, runtime=False):
                raise ValueError(f'独立验收签名校验失败：{path}')
    if app_needs_resign:
        cmds = [[CODESIGN, '--force', '--sign', identity, '--timestamp=none', str(t)] for t in nested_sign_targets(app)]
        execute_app_sign_commands(cmds, requirement, helpers, source_sha)
        if not verify(app, requirement, runtime=False):
            raise ValueError(f'独立验收签名校验失败：{app}')


def sign_app(app, parent, fingerprint, isolated):
    if app.is_symlink() or not app.is_dir() or app.suffix != '.app' or not parent.is_dir():
        raise ValueError('需要有效的 App 包和 Helper 目录')
    app = app.resolve()
    parent = parent.resolve()
    info = app / 'Contents/Info.plist'
    name = plistlib.loads(info.read_bytes())['CFBundleExecutable'] if info.is_file() else app.stem
    if not isinstance(name, str) or name in ('', '.', '..') or '/' in name:
        raise ValueError('无效的 CFBundleExecutable')
    siblings = sorted(p for p in parent.iterdir() if p.name.startswith(name + ' Helper') and p.suffix == '.app')
    if any(p.is_symlink() or not p.is_dir() for p in siblings):
        raise ValueError('同级 Helper 必须为真实目录')
    args = parent / 'args.gn'
    args_gn = args.read_text() if args.is_file() else ''
    if isolated:
        sign_isolated(app, parent, siblings, args_gn, fingerprint)
        return

    keychain, identity, fingerprint = developer_id(fingerprint)
    requirement = DMG['developer_id_requirement'](identity, fingerprint)
    source = Path(os.environ['CHROMIUM_ROOT']) / 'src' if os.environ.get('CHROMIUM_ROOT') else app.parent.parent.parent
    commit = (BROWSER / 'CHROMIUM_COMMIT').read_text().strip()
    build = {'source': {'chromium': {'sha': commit}}}
    with tempfile.TemporaryDirectory() as tmp, DMG['signing_entitlements'](
            app, build, tmp, True, source=source) as permissions:
        # 组件构建的动态库位于 App 外，运行时的库验证也要求其团队一致。
        if (parent == app.parent and parent.parent == (source / 'out').resolve()
                and re.search(r'^is_component_build\s*=\s*true\s*$', args_gn, re.M)):
            siblings.extend(sorted(p for p in parent.glob('*.dylib') if DMG['is_macho'](p)))
        commands = DMG['sign_plan'](app, identity, str(keychain), True, permissions, fingerprint)
        # 先检查主包及嵌套组件，避免覆盖已公证且签名完整的 App。
        def invalid_signature():
            for command in reversed(commands[:-1]):
                path = Path(command[-1])
                role = 'app' if path == app else DMG['helper_role'](path)
                if not verify(path, requirement, entitlements=permissions.get(role)):
                    return path
            try:
                verify_xray_helpers(app, requirement, mode='require-manifest')
            except (ValueError, OSError, KeyError):
                return app
            return None

        needs_resign = invalid_signature()
        helpers, source_sha = (verify_xray_helpers(app, requirement, mode='pre-sign') if needs_resign else ([], None))

        for path in siblings:
            entitlement = permissions.get(DMG['helper_role'](path))
            if verify(path, requirement, entitlements=entitlement):
                continue
            command = [CODESIGN, '--force', '--sign', fingerprint, '--keychain', str(keychain),
                       '--timestamp', '--options', 'runtime']
            if entitlement:
                command.extend(['--entitlements', entitlement])
            subprocess.run([*command, str(path)], check=True)
            if not verify(path, requirement, entitlements=entitlement):
                raise ValueError(f'同级组件签名校验失败：{path}')

        if needs_resign:
            # 外层 App 不使用 --deep，避免重签已封存摘要的 Helpers/xray 并破坏其清单。
            app_commands = [[CODESIGN, *command[1:]] for command in commands[:-1]]
            execute_app_sign_commands(app_commands, requirement, helpers, source_sha)
            failed = invalid_signature()
            if failed:
                raise ValueError(f'Developer ID 签名校验失败：{failed}')
    print(f'已验证 {identity}、安全时间戳及强化运行时：{app}')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('path', type=Path)
    parser.add_argument('parent', type=Path, nargs='?')
    parser.add_argument('fingerprint', nargs='?', default='')
    parser.add_argument('--dmg', action='store_true')
    args = parser.parse_args()
    local = os.environ.get('AEGIS_MACOS_LOCAL_ACCEPTANCE', '0')
    if local not in ('0', '1'):
        raise ValueError('AEGIS_MACOS_LOCAL_ACCEPTANCE 仅支持 0 或 1')
    if args.dmg:
        if (local != '0' or args.parent or args.path.suffix != '.dmg' or args.path.is_symlink()
                or not args.path.is_file()):
            raise ValueError('需要本机打包生成的 DMG 文件')
        keychain, identity, fingerprint = developer_id('')
        subprocess.run([CODESIGN, '--force', '--sign', fingerprint, '--keychain', str(keychain),
                        '--timestamp', str(args.path)], check=True)
        subprocess.run([CODESIGN, '--verify', '--strict', '--test-requirement',
                        DMG['developer_id_requirement'](identity, fingerprint), str(args.path)], check=True)
        return
    sign_app(args.path, args.parent or args.path.parent, args.fingerprint, local == '1')


if __name__ == '__main__':
    try:
        main()
    except subprocess.CalledProcessError as error:
        sys.exit(error.returncode)
    except (ValueError, OSError, KeyError) as error:
        sys.exit(str(error))
