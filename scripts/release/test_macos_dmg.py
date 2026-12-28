#!/usr/bin/env python3
import ast
import base64
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import platform
import plistlib
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import ANY, Mock, patch

import importlib.util
spec = importlib.util.spec_from_file_location('macos_dmg', Path(__file__).with_name('macos-dmg.py'))
dmg = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dmg)

SHA = 'a' * 40
ROOT = Path(__file__).resolve().parents[2]
DEVELOPER_ID = f'Developer ID Application: Example ({dmg.SIGNING["DEVELOPER_ID_TEAM"]})'
FINGERPRINT = dmg.SIGNING['DEVELOPER_ID_SHA1']


def make_binding(checkout_root, sha, repo, _env=None, **_kw):
    resolved = Path(checkout_root).resolve()

    def fake_runner(command, **_kwargs):
        if '--show-toplevel' in command:
            return subprocess.CompletedProcess(command, 0, str(resolved) + '\n', '')
        if 'rev-parse' in command:
            return subprocess.CompletedProcess(command, 0, sha + '\n', '')
        if 'remote.origin.url' in command:
            return subprocess.CompletedProcess(command, 0, f'https://github.com/{repo}.git\n', '')
        if 'status' in command:
            return subprocess.CompletedProcess(command, 0, '', '')
        raise AssertionError(f'Unexpected git command: {command}')

    return dmg.verify_github_actions_checkout_repository(
        resolved,
        sha,
        repo,
        {
            'GITHUB_ACTIONS': 'true',
            'GITHUB_RUN_ID': '123',
            'GITHUB_RUN_ATTEMPT': '1',
            'GITHUB_REPOSITORY': repo,
            'GITHUB_SHA': sha,
        },
        expected_root=resolved,
        runner=fake_runner,
    )


def environment(**extra):
    base = {
        'GITHUB_REPOSITORY': 'gcsagroup/aegis-browser',
        'GITHUB_EVENT_NAME': 'workflow_dispatch',
        'MACOS_OPERATION': 'access',
        'MACOS_VERSION': '6.1.0.266',
        'MACOS_SIGNING_MODE': 'ad-hoc',
        'AEGIS_IOS_RUNNER_LABEL': 'aegis-ios-upstream-migration',
        'MACOS_ARCH': 'arm64',
        'GITHUB_SHA': SHA,
    }
    base.update(extra)
    return base


class MacosDmgTests(unittest.TestCase):
    @unittest.skipUnless(platform.system() == 'Darwin', 'requires macOS lockf')
    def test_local_media_relative_chromium_root_survives_lock_reentry(self):
        script = ROOT / 'apps/browser/scripts/build-mac-local-media.sh'
        with tempfile.TemporaryDirectory() as directory:
            caller = Path(directory).resolve()
            checkout = caller / 'physical checkout'
            src = checkout / 'src'
            release = src / 'out/AegisRelease'
            release.mkdir(parents=True)
            (release / 'args.gn').touch()
            (caller / 'chromium').symlink_to(checkout)
            for tool, body in [
                ('buildtools/mac/gn', 'echo "$CHROMIUM_ROOT"; pwd -P; echo "$1 $2"'),
                ('third_party/ninja/ninja', 'exit 42'),
            ]:
                stub = src / tool
                stub.parent.mkdir(parents=True)
                stub.write_text('#!/bin/bash\n' + body + '\n')
                stub.chmod(0o755)
            stub_bin = caller / 'bin'
            stub_bin.mkdir()
            py_stub = stub_bin / 'python3'
            py_stub.write_text(
                '#!/bin/bash\n'
                'if [[ "$1" == -B && "$2" == */verify-build-source.py ]]; then exit 0; fi\n'
                f'exec "{sys.executable}" "$@"\n'
            )
            py_stub.chmod(0o755)
            result = subprocess.run(
                ['/bin/bash', str(script)], cwd=caller, capture_output=True, text=True,
                env=dict(os.environ, PATH=f'{stub_bin}:{os.environ.get("PATH", "")}',
                         CHROMIUM_ROOT='chromium', DEPOT_TOOLS_DIR=str(caller / 'tools'),
                         AEGIS_MAC_LOCAL_MEDIA_JOBS='1'),
            )
            self.assertEqual(result.returncode, 42, result.stderr)
            self.assertEqual(result.stdout.splitlines(), [str(checkout), str(src), 'gen out/AegisMediaLocal'])

    def test_local_media_uses_ad_hoc_signing_executor(self):
        script = ROOT / 'apps/browser/scripts/build-mac-local-media.sh'
        program = script.read_text().split("<<'PY'\n", 1)[1].split('\nPY', 1)[0]
        code = compile(program, str(script), 'exec')
        info = {'AegisProductVersion': '1', 'AegisProductVersionLabel': 'Local'}
        versions = {'product_version': lambda _: ('1', 'Local')}
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory).resolve() / 'out/AegisMediaLocal'
            source = out / 'Aegis Browser.app'
            framework = Path('Contents/Frameworks/Aegis.framework/Versions')
            helper = framework / 'Current/Helpers/xray'
            manifest = framework / 'Current/Resources/AegisAccessCore/core-manifest.json'
            (source / framework / '1/Helpers').mkdir(parents=True)
            (source / framework / '1/Resources/AegisAccessCore').mkdir(parents=True)
            (source / framework / 'Current').symlink_to('1')
            (source / 'Contents/Info.plist').write_bytes(plistlib.dumps(info))
            (source / helper).write_bytes(b'locked')
            (source / manifest).write_bytes(b'original')
            (out / 'keep').touch()

            def sign(app, *args, **kwargs):
                self.assertEqual(app.parent.parent, out)
                self.assertEqual(app.name, source.name)
                self.assertTrue((app / framework / 'Current').is_symlink())
                for path, expected in ((helper, b'locked'), (manifest, b'original')):
                    self.assertFalse((app / path).samefile(source / path))
                    self.assertEqual((app / path).read_bytes(), expected)
                    (app / path).write_bytes(app.parent.name.encode())

            def build(fail=False):
                delivery = {key: Mock() for key in ('sign_plan', 'xray_provenance_verifier', 'run_sign_commands')}
                delivery['run_sign_commands'].side_effect = sign
                with (patch('sys.argv', ['-', str(source), str(ROOT)]),
                      patch('runpy.run_path', side_effect=[versions, delivery]),
                      patch.object(Path, 'read_text', return_value='fixture'),
                      patch('builtins.print') as publish,
                      patch.object(subprocess, 'run') as run):
                    if fail:
                        run.side_effect = subprocess.CalledProcessError(1, 'codesign')
                        with self.assertRaises(subprocess.CalledProcessError):
                            exec(code, {})
                        publish.assert_not_called()
                    else:
                        exec(code, {})
                app = delivery['run_sign_commands'].call_args.args[0]
                delivery['sign_plan'].assert_called_once_with(app, '-')
                delivery['xray_provenance_verifier'].assert_called_once_with({'signing_mode': 'ad-hoc'})
                delivery['run_sign_commands'].assert_called_once_with(
                    app, delivery['sign_plan'].return_value, ANY, product_root=ROOT, allow_presigned=True,
                    signed_provenance_verifier=delivery['xray_provenance_verifier'].return_value)
                run.assert_called_once_with(
                    ['/usr/bin/codesign', '--verify', '--deep', '--strict', str(app)], check=True)
                self.assertEqual((source / helper).read_bytes(), b'locked')
                self.assertEqual((source / manifest).read_bytes(), b'original')
                if not fail:
                    self.assertIn(str(app), str(publish.call_args_list))
                return app

            first, second = build(), build()
            self.assertNotEqual(first, second)
            self.assertFalse(build(fail=True).parent.exists())
            self.assertEqual(set(out.iterdir()), {source, out / 'keep', first.parent, second.parent})
            for app in (first, second):
                for path in (helper, manifest):
                    self.assertEqual((app / path).read_bytes(), app.parent.name.encode())

    @unittest.skipUnless(platform.system() == 'Darwin', '需要 macOS 系统签名工具')
    def test_reads_real_codesign_entitlements_as_plist(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            binary = root / 'fixture'
            shutil.copyfile('/bin/echo', binary)
            entitlements = {'com.apple.security.cs.allow-jit': True}
            plist = root / 'fixture.plist'
            plist.write_bytes(plistlib.dumps(entitlements))
            subprocess.run(['/usr/bin/codesign', '--force', '--sign', '-', '--entitlements', str(plist),
                            str(binary)], check=True, capture_output=True)
            self.assertEqual(dmg.read_signed_entitlements(binary), entitlements)

    def test_touch_id_profile_is_bound_to_current_company_build(self):
        team, bundle = dmg.SIGNING['DEVELOPER_ID_TEAM'], 'app.gcsa.aegis'
        app_id = f'{team}.{bundle}'
        group = app_id + '.webauthn'
        cert = b'test certificate'
        fingerprint = hashlib.sha1(cert).hexdigest().upper()
        claims = {'com.apple.application-identifier': app_id, 'com.apple.developer.team-identifier': team,
                  'keychain-access-groups': [group]}
        profile = {'Platform': ['OSX'], 'ProvisionsAllDevices': True, 'TeamIdentifier': [team],
                   'ApplicationIdentifierPrefix': [team], 'DeveloperCertificates': [cert],
                   'ExpirationDate': datetime.now(timezone.utc) + timedelta(days=1),
                   'Entitlements': {**claims, 'keychain-access-groups': [team + '.*']}}
        self.assertEqual(dmg.touch_id_claims(profile, team, bundle, fingerprint), claims)
        for change in ({'Platform': ['iOS']}, {'ProvisionsAllDevices': False}, {'TeamIdentifier': ['OTHER12345']},
                       {'DeveloperCertificates': [b'other']}, {'ExpirationDate': datetime(2000, 1, 1)},
                       {'Entitlements': {**claims, 'keychain-access-groups': [app_id]}}):
            with self.subTest(change=change), self.assertRaises(dmg.DeliveryError):
                dmg.touch_id_claims({**profile, **change}, team, bundle, fingerprint)
        env = {'AEGIS_APPLE_TEAM_ID': team, 'AEGIS_MACOS_DEVELOPER_ID': 'Developer ID Application: Test (' + team + ')',
               'AEGIS_MACOS_DEVELOPER_ID_FINGERPRINT': fingerprint, 'AEGIS_MACOS_TOUCH_ID_PROFILE_BASE64':
               base64.b64encode(b'test profile').decode()}
        with tempfile.TemporaryDirectory() as temporary, patch.object(dmg, 'verified_profile', return_value=profile):
            root = Path(temporary)
            app = root / 'Aegis Browser.app'
            contents = app / 'Contents'
            binary = contents / 'Frameworks/Aegis Browser Framework.framework/Aegis Browser Framework'
            binary.parent.mkdir(parents=True)
            (contents / 'Info.plist').write_bytes(plistlib.dumps({'CFBundleExecutable': 'Aegis Browser',
                                                                 'CFBundleIdentifier': bundle}))
            binary.write_bytes(b'.app.gcsa.aegis.webauthn\0')
            with self.assertRaisesRegex(dmg.DeliveryError, '需要重新构建'):
                with dmg.touch_id_entitlements(app, {}, env, root):
                    self.fail('编译期团队为空的旧包不应进入签名步骤')
            destination = contents / 'embedded.provisionprofile'
            self.assertFalse(destination.exists())
            binary.write_bytes(group.encode() + b'\0')
            app_plist = root / 'base.plist'
            original = {'com.apple.security.device.camera': True}
            app_plist.write_bytes(plistlib.dumps(original))
            base = {'app': str(app_plist), 'renderer': 'renderer.plist', 'gpu': 'gpu.plist'}
            with patch.object(dmg, '_run', return_value=subprocess.CompletedProcess([], 0, plistlib.dumps(claims))):
                with dmg.touch_id_entitlements(app, base, env, root) as result:
                    self.assertEqual(plistlib.loads(Path(result['app']).read_bytes()), {**original, **claims})
                    self.assertEqual(destination.read_bytes(), b'test profile')
                    self.assertEqual(result['renderer'], base['renderer'])
                    keychain = root / 'job.keychain-db'
                    keychain.touch()
                    with patch.dict(dmg.SIGNING, DEVELOPER_ID_SHA1=fingerprint):
                        commands = dmg.sign_plan(app, env['AEGIS_MACOS_DEVELOPER_ID'], str(keychain),
                                                 True, result, fingerprint)
                    main = next(command for command in commands if '--sign' in command and command[-1] == str(app))
                    self.assertEqual(main[main.index('--entitlements') + 1], result['app'])
                    self.assertEqual(main[main.index('--sign') + 1], fingerprint)
                    with self.assertRaisesRegex(dmg.DeliveryError, '临时签名'):
                        dmg.sign_plan(app, '-', entitlements=result)
            self.assertEqual(plistlib.loads(app_plist.read_bytes()), original)
            with patch.object(dmg, '_run', return_value=subprocess.CompletedProcess([], 0, plistlib.dumps({}))):
                with self.assertRaisesRegex(dmg.DeliveryError, '签名后'):
                    with dmg.touch_id_entitlements(app, base, env, root):
                        pass

    def test_distribution_signing_covers_nested_code_with_pinned_entitlements(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            app, env, report, calls, runner = self.package_fixture(root)
            src = app.parent.parent.parent
            for filename in ('app-entitlements.plist', 'helper-renderer-entitlements.plist', 'helper-gpu-entitlements.plist'):
                path = src / 'chrome/app' / filename
                path.parent.mkdir(exist_ok=True)
                path.write_bytes(plistlib.dumps({'com.apple.security.cs.allow-jit': True}))
            subprocess.run(['git', 'init', '-q', str(src)], check=True)
            subprocess.run(['git', '-C', str(src), 'add', 'chrome/app'], check=True)
            subprocess.run(['git', '-C', str(src), '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
                            'commit', '-qm', 'pinned entitlements'], check=True)
            chromium_sha = subprocess.check_output(['git', '-C', str(src), 'rev-parse', 'HEAD'], text=True).strip()
            report['source']['chromium'] = {'sha': chromium_sha}
            # A changed checkout plist must not influence the admitted app's signing.
            (src / 'chrome/app/app-entitlements.plist').write_bytes(plistlib.dumps({'com.apple.security.get-task-allow': True}))
            binaries = []
            for relative in ('Contents/MacOS/Browser', 'Contents/Frameworks/libcodec.dylib',
                             'Contents/Frameworks/GCSA Aegis Helper (Renderer).app/Contents/MacOS/Renderer',
                             'Contents/Frameworks/GCSA Aegis Helper (GPU).app/Contents/MacOS/GPU',
                             'Contents/Frameworks/GCSA Aegis Helper (Aperitif Renderer).app/Contents/MacOS/Renderer',
                             'Contents/Frameworks/GCSA Aegis Helper (Aperitif GPU).app/Contents/MacOS/GPU',
                             'Contents/Frameworks/GCSA Aegis Helper (Aperitif Alerts).app/Contents/MacOS/Alerts',
                             'Contents/Helpers/crashpad_handler'):
                path = app / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b'\xcf\xfa\xed\xfe' + bytes(28))
                binaries.append(relative)
            keychain = root / 'job.keychain-db'
            keychain.touch()
            env.update(MACOS_SIGNING_MODE='developer-id', MACOS_NOTARIZATION_SIGNING='1',
                       AEGIS_MACOS_DEVELOPER_ID=DEVELOPER_ID, AEGIS_MACOS_DEVELOPER_ID_FINGERPRINT=FINGERPRINT,
                       AEGIS_MACOS_SIGNING_KEYCHAIN=str(keychain))
            roles = []

            def inspect(command):
                runner(command)
                if '--entitlements' in command:
                    path = Path(command[command.index('--entitlements') + 1])
                    self.assertEqual(plistlib.loads(path.read_bytes()), {'com.apple.security.cs.allow-jit': True})
                    roles.append((Path(command[-1]).name, path.name))

            with patch.object(dmg, 'verify_app_identity', return_value=report), \
                    patch.object(dmg, 'verify_product_repository', side_effect=make_binding):
                receipt = dmg.package(env, inspect)
            signing = [command for command in calls if '--force' in command and not command[-1].endswith('.dmg')]
            self.assertTrue(all('--timestamp' in command and '--timestamp=none' not in command and
                                command[command.index('--options') + 1] == 'runtime' for command in signing))
            self.assertCountEqual(roles, [
                (app.name, 'app-entitlements.plist'),
                ('GCSA Aegis Helper (Renderer).app', 'helper-renderer-entitlements.plist'),
                ('GCSA Aegis Helper (GPU).app', 'helper-gpu-entitlements.plist'),
                ('GCSA Aegis Helper (Aperitif Renderer).app', 'helper-renderer-entitlements.plist'),
                ('GCSA Aegis Helper (Aperitif GPU).app', 'helper-gpu-entitlements.plist'),
            ])
            signed = [command[-1] for command in signing]
            for relative in binaries:
                self.assertTrue(any(path.endswith('/' + relative) for path in signed))
            self.assertTrue(signed[-1].endswith('/' + app.name))
            self.assertTrue(receipt['notarizationSigning'])
            self.assertFalse(receipt['notarized'])
            self.assertEqual(len(list((root / 'output').iterdir())), 2)

    @staticmethod
    def build_signed_macho64(body=b'signed-xray-body'):
        code_dir = struct.pack('>II', 0xfade0c02, 16) + b'CD012345'
        superblob_len = 12 + 8 + len(code_dir)
        superblob = (
            struct.pack('>III', 0xfade0cc0, superblob_len, 1)
            + struct.pack('>II', 0, 20)
            + code_dir
        )
        dataoff = 32 + 16 + len(body)
        header = struct.pack('<IIIIIIII', 0xfeedfacf, 0x0100000c, 0, 2, 1, 16, 0, 0)
        lc_sig = struct.pack('<IIII', 0x1d, 16, dataoff, len(superblob))
        return header + lc_sig + body + superblob

    def test_bundled_helpers_xray_is_signed_and_sealed_before_framework_in_both_modes(self):
        for notarization_signing in (False, True):
            with self.subTest(notarization_signing=notarization_signing), tempfile.TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                app, env, report, calls, runner = self.package_fixture(root)
                src = app.parent.parent.parent
                for filename in ('app-entitlements.plist', 'helper-renderer-entitlements.plist', 'helper-gpu-entitlements.plist'):
                    path = src / 'chrome/app' / filename
                    path.parent.mkdir(exist_ok=True)
                    path.write_bytes(plistlib.dumps({'com.apple.security.cs.allow-jit': True}))
                subprocess.run(['git', 'init', '-q', str(src)], check=True)
                subprocess.run(['git', '-C', str(src), 'add', 'chrome/app'], check=True)
                subprocess.run(['git', '-C', str(src), '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
                                'commit', '-qm', 'pinned entitlements'], check=True)
                report['source']['chromium'] = {
                    'sha': subprocess.check_output(['git', '-C', str(src), 'rev-parse', 'HEAD'], text=True).strip()
                }
                version_dir = app / 'Contents/Frameworks/GCSA Aegis Framework.framework/Versions/158.0.8127.89'
                (version_dir / 'Helpers').mkdir(parents=True)
                (version_dir / 'Resources').mkdir(parents=True)
                (app / 'Contents/Frameworks/GCSA Aegis Framework.framework/Versions/Current').symlink_to('158.0.8127.89')
                unsigned_xray = b'\xcf\xfa\xed\xfe' + bytes(28) + b'locked-xray-core'
                source_sha = hashlib.sha256(unsigned_xray).hexdigest()
                (version_dir / 'Helpers/xray').write_bytes(unsigned_xray)

                real_read = dmg.read_notice_input
                lock_data = json.loads(real_read(dmg.NOTICE_ROOT, dmg.MAC_CORE_LOCK))
                lock_data['artifact']['sha256'] = source_sha
                fixture_lock = json.dumps(lock_data).encode()

                def read_fixture(checkout_root, rel_path):
                    if rel_path == dmg.MAC_CORE_LOCK:
                        return fixture_lock
                    if rel_path == 'scripts/licenses/access-core/go-runtime.json':
                        inv = json.loads(real_read(checkout_root, rel_path))
                        inv['macosLockSha256'] = hashlib.sha256(fixture_lock).hexdigest()
                        return json.dumps(inv).encode()
                    return real_read(checkout_root, rel_path)

                if notarization_signing:
                    keychain = root / 'job.keychain-db'
                    keychain.touch()
                    env.update(MACOS_SIGNING_MODE='developer-id', MACOS_NOTARIZATION_SIGNING='1',
                               AEGIS_MACOS_DEVELOPER_ID=DEVELOPER_ID,
                               AEGIS_MACOS_DEVELOPER_ID_FINGERPRINT=FINGERPRINT,
                               AEGIS_MACOS_SIGNING_KEYCHAIN=str(keychain))

                observed = {}

                def sign_mutating_runner(command):
                    if '--force' in command:
                        target = Path(command[-1])
                        if target.name == 'xray':
                            target.write_bytes(self.build_signed_macho64(b'locked-xray-core-signed-cms'))
                            observed['signed_xray_sha'] = hashlib.sha256(target.read_bytes()).hexdigest()
                        elif target.name.endswith('.framework'):
                            manifest_file = target / 'Versions/158.0.8127.89/Resources/AegisAccessCore/core-manifest.json'
                            self.assertTrue(manifest_file.is_file())
                            observed['manifest_at_framework_sign'] = json.loads(manifest_file.read_text('utf-8'))
                    if command[0].endswith('hdiutil'):
                        staged_app = root / 'output/stage' / app.name
                        notices_bytes = (staged_app / 'Contents/Resources/AegisThirdPartyNotices.txt').read_bytes()
                        self.assertIn(b'Patch, source lock and build instructions:', notices_bytes)
                        final_xray = staged_app / 'Contents/Frameworks/GCSA Aegis Framework.framework/Versions/158.0.8127.89/Helpers/xray'
                        observed['final_xray_sha'] = hashlib.sha256(final_xray.read_bytes()).hexdigest()
                    runner(command)

                with patch.object(dmg, 'verify_app_identity', return_value=report), \
                        patch.object(dmg, 'verify_product_repository', side_effect=make_binding), \
                        patch('third_party_notices.read', side_effect=read_fixture), \
                        patch.object(dmg, 'read_notice_input', side_effect=read_fixture):
                    dmg.package(env, sign_mutating_runner)

                self.assertIn('signed_xray_sha', observed)
                self.assertEqual(observed['signed_xray_sha'], observed['final_xray_sha'])
                self.assertEqual(observed['manifest_at_framework_sign']['binaryRelativePath'], 'Helpers/xray')
                self.assertEqual(observed['manifest_at_framework_sign']['binarySha256'], observed['final_xray_sha'])
                self.assertEqual(observed['manifest_at_framework_sign']['sourceArtifactSha256'], source_sha)

    def test_unrelated_macho_with_handwritten_manifest_is_rejected_before_signing(self):
        for kind, payload in (
            ('unsigned-magic', b'\xcf\xfa\xed\xfe' + bytes(28) + b'unrelated-unsigned-xray'),
            ('unauthenticated-signed', self.build_signed_macho64(b'unrelated-adhoc-xray')),
        ):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                app, env, report, calls, runner = self.package_fixture(root)
                version_dir = app / 'Contents/Frameworks/GCSA Aegis Framework.framework/Versions/158.0.8127.89'
                (version_dir / 'Helpers').mkdir(parents=True)
                (version_dir / 'Resources/AegisAccessCore').mkdir(parents=True)
                (app / 'Contents/Frameworks/GCSA Aegis Framework.framework/Versions/Current').symlink_to('158.0.8127.89')
                locked_sha = hashlib.sha256(b'real-locked-xray').hexdigest()
                (version_dir / 'Helpers/xray').write_bytes(payload)
                (version_dir / 'Resources/AegisAccessCore/core-manifest.json').write_text(json.dumps({
                    'schemaVersion': 2,
                    'binaryRelativePath': 'Helpers/xray',
                    'binarySha256': hashlib.sha256(payload).hexdigest(),
                    'sourceArtifactSha256': locked_sha,
                    'exclusiveLoopbackTcp': True,
                    'parentExitWatch': True,
                    'parentHeldListenerLease': True,
                    'systemAllocatedTcpPort': True,
                    'localHttpNoAuth': True,
                    'localSocks5NoAuth': True,
                }), encoding='utf-8')

                real_read = dmg.read_notice_input
                lock_data = json.loads(real_read(dmg.NOTICE_ROOT, dmg.MAC_CORE_LOCK))
                lock_data['artifact']['sha256'] = locked_sha
                fixture_lock = json.dumps(lock_data).encode()

                def read_fixture(checkout_root, rel_path):
                    if rel_path == dmg.MAC_CORE_LOCK:
                        return fixture_lock
                    if rel_path == 'scripts/licenses/access-core/go-runtime.json':
                        inv = json.loads(real_read(checkout_root, rel_path))
                        inv['macosLockSha256'] = hashlib.sha256(fixture_lock).hexdigest()
                        return json.dumps(inv).encode()
                    return real_read(checkout_root, rel_path)

                with patch.object(dmg, 'verify_app_identity', return_value=report), \
                        patch.object(dmg, 'verify_product_repository', side_effect=make_binding), \
                        patch('third_party_notices.read', side_effect=read_fixture), \
                        patch.object(dmg, 'read_notice_input', side_effect=read_fixture):
                    with self.assertRaises(ValueError):
                        dmg.package(env, runner)
                    self.assertEqual(calls, [])
                    commands = dmg.sign_plan(app, '-')
                    with self.assertRaises(dmg.DeliveryError):
                        dmg.run_sign_commands(app, commands, runner)
                    self.assertEqual(calls, [])

    def test_ad_hoc_presigned_xray_accepts_only_verified_pinned_build_identities_and_valid_manifest(self):
        dev_id_req, legacy_req = dmg.default_build_signing_requirements()
        self.assertEqual(dev_id_req, dmg.SIGNING['DEVELOPER_ID_REQUIREMENT'])
        self.assertEqual(legacy_req, dmg.MAC_CORE_DEFAULT_BUILD_REQUIREMENT)
        with self.assertRaisesRegex(dmg.DeliveryError, '临时签名'):
            dmg.xray_provenance_verifier({'signing_mode': 'ad-hoc'}, FINGERPRINT)
        with self.assertRaisesRegex(dmg.DeliveryError, 'Signing mode'):
            dmg.xray_provenance_verifier({'signing_mode': 'invalid'})

        real_verify = dmg.verify_framework_xray_codesign
        locked_sha = hashlib.sha256(b'locked-presigned-xray-source').hexdigest()
        real_read = dmg.read_notice_input
        lock_data = json.loads(real_read(dmg.NOTICE_ROOT, dmg.MAC_CORE_LOCK))
        lock_data['artifact']['sha256'] = locked_sha
        fixture_lock = json.dumps(lock_data).encode()

        def read_fixture(checkout_root, rel_path):
            if rel_path == dmg.MAC_CORE_LOCK:
                return fixture_lock
            if rel_path == 'scripts/licenses/access-core/go-runtime.json':
                inv = json.loads(real_read(checkout_root, rel_path))
                inv['macosLockSha256'] = hashlib.sha256(fixture_lock).hexdigest()
                return json.dumps(inv).encode()
            return real_read(checkout_root, rel_path)

        def setup_presigned_app(root):
            app, env, report, calls, runner = self.package_fixture(root)
            framework = app / 'Contents/Frameworks/GCSA Aegis Framework.framework'
            version_dir = framework / 'Versions/158.0.8127.89'
            (version_dir / 'Helpers').mkdir(parents=True)
            (version_dir / 'Resources/AegisAccessCore').mkdir(parents=True)
            (framework / 'Versions/Current').symlink_to('158.0.8127.89')
            presigned = self.build_signed_macho64(b'presigned-xray-payload')
            binary = version_dir / 'Helpers/xray'
            binary.write_bytes(presigned)
            manifest = dmg.seal_framework_xray_manifest(version_dir, locked_sha)
            return app, env, report, calls, runner, framework, version_dir, binary, manifest

        def make_resigning_runner(base_runner):
            def _run(command):
                if '--force' in command and Path(command[-1]).name == 'xray':
                    Path(command[-1]).write_bytes(self.build_signed_macho64(b'adhoc-resigned-xray'))
                base_runner(command)
            return _run

        real_subprocess_run = subprocess.run
        codesign_calls = []

        def fake_subprocess_for(predicate):
            def _run(cmd, **kw):
                if cmd[0] != sys.executable:
                    return real_subprocess_run(cmd, **kw)
                req = cmd[cmd.index('--test-requirement') + 1]
                name = Path(cmd[-1]).name
                codesign_calls.append((req, name))
                return subprocess.CompletedProcess(cmd, 0 if predicate(req, name) else 1, b'', b'')
            return _run

        # Both pinned build identities (new Developer ID and legacy build cert) pass with valid manifest.
        for label, allowed_req in (('pinned-developer-id', dev_id_req), ('legacy-build-cert', legacy_req)):
            with self.subTest(accepted=label), tempfile.TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                app, env, report, calls, runner, _, _, _, _ = setup_presigned_app(root)
                codesign_calls.clear()

                with patch.object(dmg, 'verify_app_identity', return_value=report), \
                        patch.object(dmg, 'verify_product_repository', side_effect=make_binding), \
                        patch.object(dmg, 'verify_framework_xray_codesign',
                                     side_effect=lambda vd, b, reqs=None: real_verify(vd, b, reqs, codesign_bin=sys.executable)), \
                        patch('third_party_notices.subprocess.run',
                              side_effect=fake_subprocess_for(lambda req, _name, target=allowed_req: req == target)), \
                        patch('third_party_notices.read', side_effect=read_fixture), \
                        patch.object(dmg, 'read_notice_input', side_effect=read_fixture):
                    receipt = dmg.package(env, make_resigning_runner(runner))
                self.assertEqual(receipt['signingMode'], 'ad-hoc')
                self.assertTrue(calls)
                self.assertIn((allowed_req, 'xray'), codesign_calls)
                self.assertIn((allowed_req, 'GCSA Aegis Framework.framework'), codesign_calls)

        # Unauthenticated signer and split signature (xray != framework pin) are rejected before signing.
        for label, predicate in (
            ('unauthenticated-cert', lambda _req, _name: False),
            ('split-pin-xray-vs-framework',
             lambda req, name: (req == dev_id_req and name == 'xray') or
                               (req == legacy_req and name.endswith('.framework'))),
        ):
            with self.subTest(rejected_signer=label), tempfile.TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                app, env, report, calls, runner, _, _, _, _ = setup_presigned_app(root)
                with patch.object(dmg, 'verify_app_identity', return_value=report), \
                        patch.object(dmg, 'verify_product_repository', side_effect=make_binding), \
                        patch.object(dmg, 'verify_framework_xray_codesign',
                                     side_effect=lambda vd, b, reqs=None: real_verify(vd, b, reqs, codesign_bin=sys.executable)), \
                        patch('third_party_notices.subprocess.run', side_effect=fake_subprocess_for(predicate)), \
                        patch('third_party_notices.read', side_effect=read_fixture), \
                        patch.object(dmg, 'read_notice_input', side_effect=read_fixture):
                    with self.assertRaisesRegex(ValueError, 'no authenticated signing provenance'):
                        dmg.package(env, runner)
                    self.assertEqual(calls, [])
                    with self.assertRaisesRegex(dmg.DeliveryError, 'no authenticated signing provenance'):
                        dmg.run_sign_commands(
                            app, dmg.sign_plan(app, '-'), runner,
                            allow_presigned=True,
                            signed_provenance_verifier=dmg.xray_provenance_verifier({'signing_mode': 'ad-hoc'}),
                        )
                    self.assertEqual(calls, [])

        # Missing, stale, malformed, or incomplete manifests are rejected even when codesign accepts pinned cert.
        def mutate_manifest(kind, path):
            if kind == 'missing':
                path.unlink()
                return
            if kind == 'invalid-json':
                path.write_text('{not-json', encoding='utf-8')
                return
            data = json.loads(path.read_text('utf-8'))
            if kind == 'wrong-binary-sha':
                data['binarySha256'] = '0' * 64
            elif kind == 'wrong-source-sha':
                data['sourceArtifactSha256'] = 'f' * 64
            elif kind == 'missing-source-sha':
                data.pop('sourceArtifactSha256')
            elif kind == 'flag-false':
                data['exclusiveLoopbackTcp'] = False
            elif kind == 'legacy-binary-path':
                data['binaryPath'] = '/tmp/xray'
            elif kind == 'wrong-schema':
                data['schemaVersion'] = 1
            path.write_text(json.dumps(data), encoding='utf-8')

        for kind in ('missing', 'invalid-json', 'wrong-binary-sha', 'wrong-source-sha',
                     'missing-source-sha', 'flag-false', 'legacy-binary-path', 'wrong-schema'):
            with self.subTest(invalid_manifest=kind), tempfile.TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                app, env, report, calls, runner, _, _, _, manifest = setup_presigned_app(root)
                mutate_manifest(kind, manifest)
                codesign_calls.clear()
                with patch.object(dmg, 'verify_app_identity', return_value=report), \
                        patch.object(dmg, 'verify_product_repository', side_effect=make_binding), \
                        patch.object(dmg, 'verify_framework_xray_codesign',
                                     side_effect=lambda vd, b, reqs=None: real_verify(vd, b, reqs, codesign_bin=sys.executable)), \
                        patch('third_party_notices.subprocess.run',
                              side_effect=fake_subprocess_for(lambda req, _name: req == dev_id_req)), \
                        patch('third_party_notices.read', side_effect=read_fixture), \
                        patch.object(dmg, 'read_notice_input', side_effect=read_fixture):
                    with self.assertRaises(ValueError):
                        dmg.package(env, runner)
                    self.assertEqual(calls, [])
                    self.assertEqual(codesign_calls, [])

        # Production developer-id mode keeps the stricter subject.CN-pinned requirement (not relaxed).
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            _, _, _, _, _, _, version_dir, binary, _ = setup_presigned_app(root)
            dev_verifier = dmg.xray_provenance_verifier(
                {'signing_mode': 'developer-id', 'identity': DEVELOPER_ID}, FINGERPRINT
            )
            seen = []
            with patch.object(dmg, 'verify_framework_xray_codesign',
                              side_effect=lambda vd, b, reqs=None: (seen.extend(reqs or ()), real_verify(vd, b, reqs, codesign_bin=sys.executable))), \
                    patch('third_party_notices.subprocess.run',
                          side_effect=fake_subprocess_for(lambda req, _name: req == dev_id_req)):
                with self.assertRaisesRegex(ValueError, 'no authenticated signing provenance'):
                    dev_verifier(version_dir, binary)
            self.assertNotIn(dev_id_req, seen)
            self.assertEqual(seen[0], legacy_req)
            self.assertIn(f'certificate leaf[subject.CN] = "{DEVELOPER_ID}"', seen[1])

    def test_failed_packaging_retains_only_its_own_staging_for_diagnosis(self):
        with tempfile.TemporaryDirectory() as directory:
            app, env, report, _, _ = self.package_fixture(Path(directory).resolve())
            with patch.object(dmg, 'verify_app_identity', return_value=report), \
                    patch.object(dmg, 'verify_product_repository', side_effect=make_binding):
                with self.assertRaisesRegex(RuntimeError, 'fixture failure'):
                    dmg.package(env, lambda _command: (_ for _ in ()).throw(RuntimeError('fixture failure')))
            self.assertTrue((Path(env['MACOS_OUTPUT_DIR']) / 'stage' / app.name).is_dir())
            self.assertTrue(app.is_dir())

    def test_notarization_signing_cannot_use_ad_hoc_identity(self):
        with self.assertRaisesRegex(dmg.DeliveryError, 'Developer ID'):
            dmg.normalize(environment(MACOS_NOTARIZATION_SIGNING='1'))

    def package_fixture(self, root):
        src = root / 'chromium/src'
        (src / 'chrome').mkdir(parents=True)
        (src / 'chrome/BUILD.gn').touch()
        (src / 'build').mkdir()
        app = src / 'out/AegisRelease/GCSA-aegis.app'
        (app / 'Contents').mkdir(parents=True)
        (app / 'Contents' / 'Info.plist').write_text('plist')
        identity = app.parent / '.aegis'
        identity.mkdir()
        (identity / 'build-manifest.json').write_text('{}')
        report = {'verified': True, 'localCandidate': True,
                  'checks': {'patchLineageMatches': True, 'overlayMatches': True, 'gnArgsMatch': True},
                  'source': {'root': {'sha': SHA}}}
        calls = []

        def runner(command):
            calls.append(command)
            if command[0].endswith('hdiutil'):
                Path(command[-1]).write_bytes(b'fixture-dmg')

        env = environment(MACOS_APP_PATH=str(app), AEGIS_MACOS_APP_ROOT=str(app.parent),
                          MACOS_OUTPUT_DIR=str(root / 'output'), GITHUB_SHA='b' * 40,
                          MACOS_EXPECTED_SOURCE_SHA=SHA)
        return app, env, report, calls, runner

    def fake_verifier(self, report, *, origin_repo='gcsagroup/aegis-browser', head_sha=SHA):
        real_run = subprocess.run

        def run(command, **kwargs):
            if command[0] == "/bin/cp":
                return real_run(command, **kwargs)
            if command[0] == 'git':
                if 'status' in command:
                    value = ''
                elif '--show-toplevel' in command:
                    value = str(Path(command[command.index('-C') + 1]).resolve()) + '\n'
                elif 'config' in command and 'remote.origin.url' in command:
                    if not origin_repo:
                        raise subprocess.CalledProcessError(1, command)
                    value = f'https://github.com/{origin_repo}.git\n'
                else:
                    value = head_sha + '\n'
            else:
                value = json.dumps(report)
            return subprocess.CompletedProcess(command, 0, value, '')
        return patch.object(dmg.subprocess, 'run', side_effect=run)

    def test_receipt_uses_verified_app_source_and_separate_wrapper_sha(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            app, env, report, calls, runner = self.package_fixture(root)
            def inspect(command):
                if command[0].endswith('hdiutil'):
                    staged = root / 'output' / 'stage' / app.name / 'Contents/Resources'
                    self.assertIn(b'libtorrent-rasterbar', (staged / 'AegisThirdPartyNotices.txt').read_bytes())
                    self.assertTrue((staged / 'AegisLibtorrentRouteSource.txt').is_file())
                return runner(command)

            with self.fake_verifier(report) as verify:
                receipt = dmg.package(env, runner=inspect)
            self.assertEqual(receipt['sourceSha'], SHA)
            self.assertEqual(receipt['packagingSourceSha'], 'b' * 40)
            self.assertEqual(receipt['appBuildIdentity'], report)
            self.assertGreaterEqual(verify.call_count, 2)
            self.assertIn(str(app), verify.call_args.args[0])
            self.assertTrue(calls)
            self.assertFalse((app / 'Contents/Resources/AegisThirdPartyNotices.txt').exists())

    def test_candidate_requires_literal_non_component_app_args(self):
        for mode in ('!false', 'true', None):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                app, env, report, calls, runner = self.package_fixture(root)
                args = 'is_official_build = false\n'
                if mode:
                    args += f'is_component_build = {mode}\n'
                (app.parent / 'args.gn').write_text(args)
                with self.fake_verifier(report), self.assertRaisesRegex(ValueError, 'is_component_build'):
                    dmg.package(env, runner=runner)
                self.assertEqual(calls, [])
                self.assertFalse(list(root.rglob('AegisThirdPartyNotices.txt')))

    def test_staged_notices_come_from_the_verified_product_checkout(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            app, env, report, calls, runner = self.package_fixture(root)
            product = root / 'product'
            env['MACOS_PRODUCT_CHECKOUT'] = str(product)
            lgpl_text = (ROOT / 'scripts/licenses/media/ffmpeg-lgpl-2.1.txt').read_bytes().rstrip()
            marker_only = (
                b'product notices\n\n'
                + b'=' * 72 + b'\n'
                + b'FFmpeg (Chromium media library) \xe2\x80\x94 LGPL-2.1-or-later\n'
                + b'Source file: scripts/licenses/media/ffmpeg-lgpl-2.1.txt\n\n'
                + b'Independent JPEG Group (IJG)\n'
                + b'modify the combined work containing the Library for your own use\n'
                + b'at a charge no more than the cost of performing the distribution\n\n'
                + lgpl_text + b'\n'
            )
            preset = 'apps/browser/args/aegis-release.gn'
            release = (ROOT / preset).read_bytes()
            delimiter = b'\n' + b'=' * 72 + b'\n'
            base = (ROOT / 'apps/browser/MACOS_THIRD_PARTY_NOTICES.txt').read_bytes()
            section = next(part for part in base.split(delimiter) if part.startswith(b'FFmpeg ('))
            valid_product_notices = b'product notices\n' + delimiter + section
            # 39e3f0fe shipped both stale claims with the current release preset.
            stale = valid_product_notices.replace(b'proprietary_codecs = true', b'proprietary_codecs = false')
            stale = stale[:stale.index(b'macOS profiles set')] + (
                b'Codec scope on this revision: proprietary_codecs = false and ffmpeg_branding = "Chromium". This\n'
                b'configuration does not enable proprietary codecs, does not bundle OpenH264, and does not include\n'
                b"FFmpeg's H.264/HEVC/AAC decoders. The LGPL grants no patent license for any patented media format.\n\n"
                + lgpl_text + b'\n'
            )
            for relative, content in {
                preset: release,
                'apps/browser/scripts/write-build-identity.mjs': b'product verifier',
                'apps/browser/MACOS_THIRD_PARTY_NOTICES.txt': valid_product_notices,
                'apps/browser/overlay/third_party/aegis_libtorrent/UPSTREAM_ROUTE_H.txt': b'product route source',
            }.items():
                path = product / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(content)

            def inspect(command):
                if command[0].endswith('hdiutil'):
                    staged = root / 'output' / 'stage' / app.name / 'Contents/Resources'
                    notices_bytes = (staged / 'AegisThirdPartyNotices.txt').read_bytes()
                    self.assertTrue(notices_bytes.startswith(valid_product_notices))
                    # Separate checkout cannot verify GitHub repository attribution offline;
                    # ad-hoc DMG records the commit without fabricating a snapshot URL or written offer.
                    self.assertIn(b'Product repository: not verified at packaging time', notices_bytes)
                    self.assertIn(b'do not redistribute', notices_bytes)
                    self.assertIn(f'Product commit: {SHA}'.encode(), notices_bytes)
                    self.assertNotIn(f'https://github.com/gcsagroup/aegis-browser/tree/{SHA}'.encode(), notices_bytes)
                    self.assertIn(b'FFmpeg linking mode: non-component build', notices_bytes)
                    self.assertEqual((staged / 'AegisLibtorrentRouteSource.txt').read_bytes(), b'product route source')
                return runner(command)

            with self.fake_verifier(report):
                dmg.package(env, runner=inspect)
            self.assertFalse((app / 'Contents/Resources/AegisThirdPartyNotices.txt').exists())

            for label, bad in (
                ('disabled', release.replace(b'proprietary_codecs = true', b'proprietary_codecs = false', 1)),
                ('duplicate', release + b'\nmedia_use_openh264 = false\n'),
                ('expression', release.replace(b'ffmpeg_branding = "Chromium"', b'ffmpeg_branding = branding')),
                ('else-if', release.replace(b'if (path_exists', b'if (true) {} else if (path_exists')),
                ('wrong-guard', release.replace(b'VideoToolbox.framework', b'Other.framework')),
            ):
                (product / preset).write_bytes(bad)
                env['MACOS_OUTPUT_DIR'] = str(root / f'output-{label}')
                calls.clear()
                with self.subTest(case=label), self.fake_verifier(report):
                    with self.assertRaisesRegex(ValueError, 'codec|FFmpeg'):
                        dmg.package(env, runner=runner)
                self.assertEqual(calls, [])
            (product / preset).write_bytes(release)

            # Older product checkout lacking FFmpeg notices or with truncated LGPL text must be rejected before signing.
            for label, bad_notices, expected_err in (
                ('stale', stale, 'missing required FFmpeg'),
                ('markers', marker_only, 'missing required FFmpeg'),
                ('legacy', b'legacy notices only\n', 'missing required FFmpeg LGPL v2.1 disclosures'),
                ('truncated', valid_product_notices[:-200] + b'\n', 'missing required FFmpeg LGPL v2.1 disclosures'),
                (
                    'duplicate-provenance',
                    valid_product_notices
                    + b'\n' + b'=' * 72 + b'\nBuild source and FFmpeg LGPL v2.1 Section 6 provenance\n'
                    + b'Product repository: gcsagroup/aegis-browser\n',
                    'must not already contain a build provenance section',
                ),
            ):
                (product / 'apps/browser/MACOS_THIRD_PARTY_NOTICES.txt').write_bytes(bad_notices)
                env['MACOS_OUTPUT_DIR'] = str(root / f'output-{label}')
                calls.clear()
                with self.subTest(case=label), self.fake_verifier(report):
                    with self.assertRaisesRegex(ValueError, expected_err):
                        dmg.package(env, runner=runner)
                self.assertEqual(calls, [])

    def test_product_repository_binding_rejects_unverified_developer_id_and_overrides(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            keychain = root / 'developer-id.keychain-db'
            keychain.touch()

            # Reject unsupported MACOS_PRODUCT_REPOSITORY override.
            _, bad_env, bad_report, bad_calls, bad_runner = self.package_fixture(root / 'override')
            bad_env['MACOS_PRODUCT_REPOSITORY'] = 'gcsagroup/aegis-browser'
            with self.fake_verifier(bad_report):
                with self.assertRaisesRegex(dmg.DeliveryError, 'MACOS_PRODUCT_REPOSITORY'):
                    dmg.package(bad_env, runner=bad_runner)
            self.assertEqual(bad_calls, [])

            # Reject developer-id packaging when offline (no GITHUB_ACTIONS=true) or using a separate checkout.
            for label, extra in (
                ('offline', {}),
                ('missing-run-id', {'GITHUB_ACTIONS': 'true', 'GITHUB_SHA': SHA}),
                ('synthetic-env', {'GITHUB_ACTIONS': 'true', 'GITHUB_SHA': SHA,
                                   'GITHUB_RUN_ID': '123', 'GITHUB_RUN_ATTEMPT': '1',
                                   'AEGIS_SYNTHETIC_GITHUB_ENV': '1'}),
                ('sha-mismatch', {'GITHUB_ACTIONS': 'true', 'GITHUB_SHA': 'b' * 40,
                                  'GITHUB_RUN_ID': '123', 'GITHUB_RUN_ATTEMPT': '1'}),
                ('separate-checkout', {'GITHUB_ACTIONS': 'true', 'GITHUB_SHA': SHA,
                                       'GITHUB_RUN_ID': '123', 'GITHUB_RUN_ATTEMPT': '1',
                                       'MACOS_PRODUCT_CHECKOUT': str(root / 'sep-product')}),
            ):
                if 'MACOS_PRODUCT_CHECKOUT' in extra:
                    sep = Path(extra['MACOS_PRODUCT_CHECKOUT'])
                    (sep / 'apps/browser/scripts').mkdir(parents=True)
                    (sep / 'apps/browser/scripts/write-build-identity.mjs').write_text('x', encoding='utf-8')
                _, d_env, d_report, d_calls, d_runner = self.package_fixture(root / label)
                d_env.update(
                    MACOS_SIGNING_MODE='developer-id',
                    AEGIS_MACOS_DEVELOPER_ID=DEVELOPER_ID,
                    AEGIS_MACOS_SIGNING_KEYCHAIN=str(keychain),
                    AEGIS_MACOS_DEVELOPER_ID_FINGERPRINT=FINGERPRINT,
                    **extra,
                )
                with self.subTest(case=label), self.fake_verifier(d_report):
                    with self.assertRaisesRegex(dmg.DeliveryError, 'GitHub Actions same-checkout'):
                        dmg.package(d_env, runner=d_runner)
                self.assertEqual(d_calls, [])

            # Real git repo: stale cached remote refs and GIT_CONFIG_PARAMETERS insteadOf cannot spoof upstream,
            # and fork repositories are rejected outright.
            repo = root / 'real-repo'
            subprocess.run(['git', 'init', '-q', str(repo)], check=True)
            (repo / 'f').write_text('one\n', encoding='utf-8')
            subprocess.run(['git', '-C', str(repo), 'add', 'f'], check=True)
            subprocess.run(['git', '-C', str(repo), '-c', 'user.name=T', '-c', 'user.email=t@example.invalid',
                            'commit', '-qm', 'one'], check=True)
            head1 = subprocess.check_output(['git', '-C', str(repo), 'rev-parse', 'HEAD'], text=True).strip()
            subprocess.run(['git', '-C', str(repo), 'remote', 'add', 'origin',
                            'https://github.com/quinn521/aegis-browser.git'], check=True)
            subprocess.run(['git', '-C', str(repo), 'update-ref', 'refs/remotes/origin/main', head1], check=True)
            fake_wrapper = repo / 'scripts/release/macos-dmg.py'
            fake_wrapper.parent.mkdir(parents=True)
            fake_wrapper.touch()
            rewrite_env = {
                'GIT_CONFIG_PARAMETERS': (
                    "'url.https://github.com/gcsagroup/aegis-browser.git.insteadOf="
                    "https://github.com/quinn521/aegis-browser.git'"
                )
            }
            with patch.object(dmg, '__file__', str(fake_wrapper)), patch.dict(os.environ, rewrite_env):
                with self.assertRaisesRegex(dmg.DeliveryError, 'canonical upstream'):
                    dmg.verify_product_repository(
                        repo, head1, 'quinn521/aegis-browser',
                        {
                            'GITHUB_ACTIONS': 'true',
                            'GITHUB_RUN_ID': '123',
                            'GITHUB_RUN_ATTEMPT': '1',
                            'GITHUB_REPOSITORY': 'quinn521/aegis-browser',
                            'GITHUB_SHA': head1,
                        },
                    )
                with self.assertRaisesRegex(dmg.DeliveryError, 'remote.origin.url'):
                    dmg.verify_product_repository(
                        repo, head1, 'gcsagroup/aegis-browser',
                        {
                            'GITHUB_ACTIONS': 'true',
                            'GITHUB_RUN_ID': '123',
                            'GITHUB_RUN_ATTEMPT': '1',
                            'GITHUB_REPOSITORY': 'gcsagroup/aegis-browser',
                            'GITHUB_SHA': head1,
                        },
                    )
            subprocess.run(['git', '-C', str(repo), 'remote', 'set-url', 'origin',
                            'https://github.com/gcsagroup/aegis-browser.git'], check=True)
            with patch.object(dmg, '__file__', str(fake_wrapper)):
                verified = dmg.verify_product_repository(
                    repo, head1, 'gcsagroup/aegis-browser',
                    {
                        'GITHUB_ACTIONS': 'true',
                        'GITHUB_RUN_ID': '123',
                        'GITHUB_RUN_ATTEMPT': '1',
                        'GITHUB_REPOSITORY': 'gcsagroup/aegis-browser',
                        'GITHUB_SHA': head1,
                    },
                )
                self.assertEqual(verified.repository, 'gcsagroup/aegis-browser')
                self.assertEqual(verified.commit, head1)
                self.assertEqual(verified.root, repo.resolve())

    def test_existing_build_lock_rejects_package_before_output_or_signing(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            app, env, report, calls, runner = self.package_fixture(root)
            lock = app.parent / '.aegis' / 'build.lock'
            lock.mkdir()
            with self.fake_verifier(report) as verify:
                with self.assertRaisesRegex(dmg.DeliveryError, 'holds'):
                    dmg.package(env, runner=runner)
            self.assertFalse(Path(env['MACOS_OUTPUT_DIR']).exists())
            self.assertEqual(calls, [])
            self.assertTrue(lock.is_dir())

    def test_developer_id_signs_every_bundle_with_verified_job_keychain(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            app, env, report, calls, runner = self.package_fixture(root)
            helper = app / 'Contents/Frameworks/Helper.app'
            helper.mkdir(parents=True)
            keychain = root / 'developer-id.keychain-db'
            keychain.touch()
            env.pop('MACOS_SIGNING_MODE')
            env.update(GITHUB_ACTIONS='true', GITHUB_RUN_ID='123', GITHUB_RUN_ATTEMPT='1', GITHUB_SHA=SHA,
                       AEGIS_MACOS_DEVELOPER_ID=DEVELOPER_ID,
                       AEGIS_MACOS_SIGNING_KEYCHAIN=str(keychain), AEGIS_MACOS_DEVELOPER_ID_FINGERPRINT=FINGERPRINT)
            def inspect_dev_id(command):
                if command[0].endswith('hdiutil'):
                    staged = root / 'output' / 'stage' / app.name / 'Contents/Resources'
                    notices_bytes = (staged / 'AegisThirdPartyNotices.txt').read_bytes()
                    self.assertIn(f'https://github.com/gcsagroup/aegis-browser/tree/{SHA}'.encode(), notices_bytes)
                    self.assertIn(b'https://github.com/gcsagroup/aegis-browser/issues', notices_bytes)
                    self.assertIn(b'FFmpeg linking mode: non-component build', notices_bytes)
                return runner(command)
            roles = {role: role + '.plist' for role in ('app', 'renderer', 'gpu')}
            with self.fake_verifier(report), patch.object(dmg, 'signing_entitlements', return_value=nullcontext(roles)):
                receipt = dmg.package(env, runner=inspect_dev_id)
            self.assertEqual(receipt['signingCertificateSha1'], FINGERPRINT)
            self.assertEqual(receipt['signingMode'], 'developer-id')
            self.assertTrue(receipt['notarizationSigning'])
            signing = [call for call in calls if '--sign' in call]
            self.assertEqual(len(signing), 3)
            self.assertEqual(Path(signing[-1][-1]).name, receipt['dmg']['name'])
            for call in signing:
                self.assertIn('--timestamp', call)
                self.assertEqual(call[call.index('--sign') + 1], FINGERPRINT)
                self.assertEqual(call[call.index('--keychain') + 1], str(keychain))
            checks = [call for call in calls if '--test-requirement' in call]
            self.assertEqual([call[-1] for call in checks], [call[-1] for call in signing[1:]])
            for check in checks:
                requirement = check[check.index('--test-requirement') + 1]
                self.assertIn(f'certificate leaf = H"{FINGERPRINT}"', requirement)
                self.assertIn(f'certificate leaf[subject.CN] = "{DEVELOPER_ID}"', requirement)
                self.assertIn(f'certificate leaf[subject.OU] = "{dmg.SIGNING["DEVELOPER_ID_TEAM"]}"', requirement)

    def test_developer_id_rejects_missing_or_replaced_fingerprint_and_downgrade(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            app, env, _, calls, runner = self.package_fixture(root)
            keychain = root / 'job.keychain-db'
            keychain.touch()
            env.update(MACOS_SIGNING_MODE='developer-id', AEGIS_MACOS_DEVELOPER_ID=DEVELOPER_ID,
                       AEGIS_MACOS_SIGNING_KEYCHAIN=str(keychain))
            for change in ({}, {'AEGIS_MACOS_DEVELOPER_ID_FINGERPRINT': 'C' * 40},
                           {'AEGIS_MACOS_DEVELOPER_ID_FINGERPRINT': FINGERPRINT, 'MACOS_NOTARIZATION_SIGNING': '0'}):
                with self.subTest(change=change), self.assertRaises(dmg.DeliveryError):
                    dmg.package({**env, **change}, runner=runner)
            self.assertFalse(Path(env['MACOS_OUTPUT_DIR']).exists())
            self.assertEqual(calls, [])
            with self.assertRaises(dmg.DeliveryError):
                dmg.sign_plan(app, DEVELOPER_ID, str(keychain), fingerprint=FINGERPRINT)

    def test_developer_id_without_verified_keychain_cannot_sign(self):
        with tempfile.TemporaryDirectory() as directory:
            app, env, report, calls, runner = self.package_fixture(Path(directory).resolve())
            env.update(MACOS_SIGNING_MODE='developer-id', AEGIS_MACOS_DEVELOPER_ID=DEVELOPER_ID)
            with self.fake_verifier(report), self.assertRaisesRegex(dmg.DeliveryError, 'keychain'):
                dmg.package(env, runner=runner)
            self.assertEqual(calls, [])

    def test_workflow_passes_setup_verified_keychain_to_package(self):
        workflow = (ROOT / '.github/workflows/macos-delivery.yml').read_text()
        self.assertIn('AEGIS_MACOS_SIGNING_KEYCHAIN: ${{ steps.identity.outputs.keychain }}',
                      workflow)
        self.assertIn('default: developer-id', workflow)
        self.assertIn("success() && inputs.signing_mode != ''", workflow)
        self.assertEqual(workflow.split('\n  internal-dmg:\n', 1)[1].count('MACOS_SIGNING_MODE: ad-hoc'), 2)

    def test_access_plan_reuses_existing_self_hosted_label_and_skips_dmg(self):
        plan = dmg.normalize(environment())
        self.assertEqual(plan['operation'], 'access')
        self.assertEqual(plan['dmg_name'], '')
        self.assertEqual(json.loads(plan['runner']),
                         ['self-hosted', 'macOS', 'ARM64', 'aegis-ios-upstream-migration'])
        self.assertNotIn('macos-26', plan['runner'])

    def test_dedicated_mac_label_wins_without_falling_back_to_github_hosted(self):
        plan = dmg.normalize(environment(AEGIS_MACOS_RUNNER_LABEL='aegis-mac-arm64'))
        self.assertEqual(plan['runner_label'], 'aegis-mac-arm64')

    def test_refuses_notarization_and_missing_runner(self):
        with self.assertRaises(dmg.DeliveryError):
            dmg.normalize(environment(MACOS_NOTARIZE='true'))
        with self.assertRaises(dmg.DeliveryError):
            dmg.normalize(environment(AEGIS_IOS_RUNNER_LABEL='', AEGIS_MACOS_RUNNER_LABEL=''))

    def test_package_signs_inside_out_without_deep_or_notary(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve() / 'apps'
            app = root / 'GCSA-aegis.app'
            helper = app / 'Contents' / 'Frameworks' / 'Helper.app'
            helper.mkdir(parents=True)
            (app / 'Contents' / 'Info.plist').write_text('plist')
            (helper / 'Info.plist').write_text('helper')
            commands = dmg.sign_plan(app, '-')
            self.assertTrue(all('--keychain' not in command for command in commands))
            signed = [Path(command[-1]) for command in commands if command[1] == '--force']
            self.assertEqual(signed, [helper, app])
            self.assertTrue(all('--deep' not in command and 'notarytool' not in command for command in commands))
            output = Path(temporary).resolve() / 'out'
            (root / '.aegis').mkdir()
            calls = []

            def runner(command):
                calls.append(command)
                if command[0].endswith('hdiutil'):
                    Path(command[-1]).write_bytes(b'dmg-bytes')

            with patch.object(dmg, 'verify_app_identity', return_value={
                    'source': {'root': {'sha': SHA}}}), \
                    patch.object(dmg, 'verify_product_repository', side_effect=make_binding):
                receipt = dmg.package(environment(
                MACOS_OPERATION='package',
                MACOS_APP_PATH=str(app),
                AEGIS_MACOS_APP_ROOT=str(root),
                MACOS_OUTPUT_DIR=str(output),
                MACOS_ACTUAL_ARCH='arm64',
                GITHUB_SHA='b' * 40,
                MACOS_EXPECTED_SOURCE_SHA=SHA,
            ), runner=runner)
            self.assertEqual(receipt['sourceSha'], SHA)
            self.assertEqual(receipt['packagingSourceSha'], 'b' * 40)
            self.assertFalse(receipt['notarized'])
            self.assertEqual(receipt['notarization'], 'skipped')
            self.assertEqual(receipt['dmg']['sha256'], hashlib.sha256(b'dmg-bytes').hexdigest())
            self.assertTrue(any(command[0].endswith('codesign') for command in calls))


    def test_package_plan_accepts_upstream_ad_hoc_and_rejects_fork_and_rehearsal_overrides(self):
        plan = dmg.normalize(environment(
            MACOS_OPERATION='package',
            MACOS_SIGNING_MODE='ad-hoc',
            MACOS_APP_PATH='/opt/aegis-apps/GCSA-aegis.app',
            AEGIS_MACOS_APP_ROOT='/opt/aegis-apps',
        ))
        self.assertEqual(plan['signing_mode'], 'ad-hoc')
        self.assertEqual(plan['dmg_name'], 'GCSA-aegis-6.1.0.266-mac-arm64.dmg')
        self.assertFalse(Path('/opt/aegis-apps/GCSA-aegis.app').exists())
        # Legacy fork rehearsal variables and temporary-ad-hoc alias must not downgrade or bypass.
        with self.assertRaisesRegex(dmg.DeliveryError, 'Developer ID'):
            dmg.normalize(environment(
                MACOS_OPERATION='package',
                MACOS_SIGNING_MODE='',
                AEGIS_MACOS_REHEARSAL_SIGNING_MODE='ad-hoc',
                MACOS_APP_PATH='/opt/aegis-apps/GCSA-aegis.app',
                AEGIS_MACOS_APP_ROOT='/opt/aegis-apps',
            ))
        with self.assertRaisesRegex(dmg.DeliveryError, 'Signing mode'):
            dmg.normalize(environment(
                MACOS_OPERATION='package',
                MACOS_SIGNING_MODE='temporary-ad-hoc',
                MACOS_APP_PATH='/opt/aegis-apps/GCSA-aegis.app',
                AEGIS_MACOS_APP_ROOT='/opt/aegis-apps',
            ))
        for repo in ('quinn521/aegis-browser', ''):
            with self.subTest(repository=repo), self.assertRaisesRegex(dmg.DeliveryError, 'canonical upstream'):
                dmg.normalize(environment(GITHUB_REPOSITORY=repo))

    def test_local_ad_hoc_packaging_works_offline_without_spoofing_and_rejects_actions_and_repos(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            app, env, report, calls, runner = self.package_fixture(root)
            for key in ('GITHUB_REPOSITORY', 'GITHUB_EVENT_NAME', 'AEGIS_IOS_RUNNER_LABEL', 'AEGIS_MACOS_RUNNER_LABEL'):
                env.pop(key, None)

            def inspect_local(command):
                if command[0].endswith('hdiutil'):
                    staged = root / 'output' / 'stage' / app.name / 'Contents/Resources'
                    notices = (staged / 'AegisThirdPartyNotices.txt').read_text('utf-8')
                    self.assertIn('Product repository: not verified at packaging time', notices)
                    self.assertNotIn('Product repository: gcsagroup/aegis-browser', notices)
                return runner(command)

            with self.fake_verifier(report):
                receipt = dmg.package(env, runner=inspect_local, local_ad_hoc=True)
            self.assertEqual(receipt['signingMode'], 'ad-hoc')
            self.assertFalse(receipt['notarized'])
            self.assertTrue(calls)

            # Standard non-local package path still fails closed when GITHUB_REPOSITORY is missing.
            with self.assertRaisesRegex(dmg.DeliveryError, 'canonical upstream'):
                dmg.normalize(dict(env, MACOS_OPERATION='package', GITHUB_EVENT_NAME='workflow_dispatch'))

            # Explicit local ad-hoc path must reject Actions indicators, non-empty repos, developer-id, and plan.
            for label, bad_extra, pattern in (
                ('github-actions', {'GITHUB_ACTIONS': 'true'}, 'not allowed in GitHub Actions'),
                ('run-id', {'GITHUB_RUN_ID': '123'}, 'not allowed in GitHub Actions'),
                ('run-attempt', {'GITHUB_RUN_ATTEMPT': '1'}, 'not allowed in GitHub Actions'),
                ('workflow', {'GITHUB_WORKFLOW': 'macOS Delivery'}, 'not allowed in GitHub Actions'),
                ('repo-id', {'GITHUB_REPOSITORY_ID': '1363949860'}, 'not allowed in GitHub Actions'),
                ('runner-env', {'RUNNER_ENVIRONMENT': 'self-hosted'}, 'not allowed in GitHub Actions'),
                ('fork-repo', {'GITHUB_REPOSITORY': 'quinn521/aegis-browser'}, 'cannot set GITHUB_REPOSITORY'),
                ('upstream-repo', {'GITHUB_REPOSITORY': 'gcsagroup/aegis-browser'}, 'cannot set GITHUB_REPOSITORY'),
                ('developer-id', {'MACOS_SIGNING_MODE': 'developer-id'}, 'requires ad-hoc signing'),
                ('notarization-signing', {'MACOS_NOTARIZATION_SIGNING': '1'}, 'Developer ID'),
                ('access-op', {'MACOS_OPERATION': 'access'}, 'requires package operation'),
                ('push-event', {'GITHUB_EVENT_NAME': 'push'}, 'does not accept this GitHub event'),
            ):
                with self.subTest(rejected=label), self.assertRaisesRegex(dmg.DeliveryError, pattern):
                    dmg.normalize({**env, 'MACOS_OPERATION': 'package', **bad_extra}, local_ad_hoc=True)

            self.assertEqual(dmg.main(['plan', '--local-ad-hoc']), 1)

    def test_package_rejects_architecture_mismatch(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve() / 'apps'
            app = root / 'GCSA-aegis.app'
            (app / 'Contents').mkdir(parents=True)
            (app / 'Contents' / 'Info.plist').write_text('plist')
            (root / '.aegis').mkdir()
            with self.assertRaisesRegex(dmg.DeliveryError, 'architecture'):
                dmg.package(environment(
                    MACOS_OPERATION='package',
                    MACOS_APP_PATH=str(app),
                    AEGIS_MACOS_APP_ROOT=str(root),
                    MACOS_OUTPUT_DIR=str(Path(temporary) / 'out'),
                    MACOS_ACTUAL_ARCH='x86_64',
                ), runner=lambda command: None)

    def test_unidentified_app_is_rejected_before_output_or_signing(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve() / 'apps'
            app = root / 'GCSA-aegis.app'
            (app / 'Contents').mkdir(parents=True)
            (app / 'Contents' / 'Info.plist').write_text('plist')
            output = Path(temporary).resolve() / 'out'
            (root / '.aegis').mkdir()
            calls = []
            def runner(command):
                calls.append(command)
                if command[0].endswith('hdiutil'):
                    Path(command[-1]).write_bytes(b'dmg')
            with self.assertRaisesRegex(dmg.DeliveryError, 'identity'):
                dmg.package(environment(MACOS_APP_PATH=str(app),
                    AEGIS_MACOS_APP_ROOT=str(root), MACOS_OUTPUT_DIR=str(output)), runner=runner)
            self.assertFalse(output.exists())
            self.assertEqual(calls, [])

    def test_identity_rejects_wrong_product_even_when_verifier_succeeds(self):
        with tempfile.TemporaryDirectory() as directory:
            app, env, report, _, _ = self.package_fixture(Path(directory).resolve())
            report['source']['root']['sha'] = 'b' * 40
            with self.fake_verifier(report):
                with self.assertRaisesRegex(dmg.DeliveryError, 'requested product SHA'):
                    dmg.verify_app_identity(app, env)

    def test_identity_requires_verified_patch_lineage_overlay_and_gn(self):
        with tempfile.TemporaryDirectory() as directory:
            app, env, report, _, _ = self.package_fixture(Path(directory).resolve())
            for field in ('patchLineageMatches', 'overlayMatches', 'gnArgsMatch'):
                altered = dict(report, checks=dict(report['checks'], **{field: False}))
                with self.subTest(field=field), self.fake_verifier(altered):
                    with self.assertRaisesRegex(dmg.DeliveryError, 'lineage, overlay and GN'):
                        dmg.verify_app_identity(app, env)

    def test_dirty_or_wrong_product_checkout_cannot_run_verifier(self):
        with tempfile.TemporaryDirectory() as directory:
            app, env, report, _, _ = self.package_fixture(Path(directory).resolve())
            for head, status, expected in ((SHA, ' M verifier', 'must be clean'),
                                           ('b' * 40, '', 'must match expected SHA')):
                with self.subTest(reason=expected), patch.object(dmg.subprocess, 'run') as run:
                    run.side_effect = [subprocess.CompletedProcess([], 0, head, ''),
                                       subprocess.CompletedProcess([], 0, status, '')]
                    with self.assertRaisesRegex(dmg.DeliveryError, expected):
                        dmg.verify_app_identity(app, env)
                    self.assertEqual(run.call_count, 2)

    def test_package_lock_excludes_competing_operation_and_releases_on_failure(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            app = root / 'GCSA-aegis.app'
            (root / '.aegis').mkdir()
            with self.assertRaisesRegex(RuntimeError, 'fixture failure'):
                with dmg.app_build_lock(app, {}):
                    self.assertTrue((root / '.aegis/build.lock').is_dir())
                    with self.assertRaisesRegex(dmg.DeliveryError, 'holds'):
                        with dmg.app_build_lock(app, {}):
                            self.fail('competing operation acquired lock')
                    raise RuntimeError('fixture failure')
            self.assertFalse((root / '.aegis/build.lock').exists())

    def test_inherited_lock_requires_live_matching_owner(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            app = root / 'GCSA-aegis.app'
            lock = root / '.aegis/build.lock'
            lock.mkdir(parents=True)
            (lock / 'package-owner').write_text(str(os.getpid()))
            with dmg.app_build_lock(app, {'AEGIS_MACOS_BUILD_LOCK_PID': str(os.getpid())}):
                self.assertTrue(lock.exists())
            self.assertTrue(lock.exists())
            with self.assertRaisesRegex(dmg.DeliveryError, 'Invalid inherited'):
                with dmg.app_build_lock(app, {'AEGIS_MACOS_BUILD_LOCK_PID': '2'}):
                    self.fail('wrong owner acquired lock')






class VerificationContextTests(unittest.TestCase):
    def test_internal_wrapper_prefers_current_display_name_over_legacy_app(self):
        # Exercise discovery only; the packaging boundary is stubbed so this
        # fixture does not build, sign or publish an app.
        with tempfile.TemporaryDirectory(prefix='aegis-dmg-display-') as directory:
            root = Path(directory).resolve()
            release = root / 'scripts/release'
            release.mkdir(parents=True)
            wrapper = release / 'macos-internal-dmg.sh'
            shutil.copy2(ROOT / 'scripts/release/macos-internal-dmg.sh', wrapper)
            output = root / 'build'
            for name in ('Aegis Browser.app', 'GCSA Aegis.app'):
                app = output / name
                (app / 'Contents/MacOS').mkdir(parents=True)
                (app / 'Contents/Info.plist').touch()
            tools = root / 'tools'
            tools.mkdir()
            python = tools / 'python3'
            python.write_text('#!/bin/bash\nprintf "%s\\n" "$MACOS_APP_PATH"\n')
            python.chmod(0o700)
            env = {
                'PATH': str(tools) + os.pathsep + os.environ.get('PATH', os.defpath),
                'HOME': str(root),
                'TMPDIR': str(root),
                'AEGIS_MACOS_APP_ROOT': str(output),
                'GITHUB_SHA': SHA,
                'MACOS_OUTPUT_DIR': str(root / 'package'),
            }
            result = subprocess.run(['bash', str(wrapper), '0.8.0', 'arm64'], env=env,
                                    text=True, stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, timeout=10)
            self.assertEqual(result.returncode, 0, result.stdout)
            self.assertEqual(result.stdout.splitlines()[0], str(output / 'Aegis Browser.app'))

    def test_internal_wrapper_marks_synthesized_github_env_as_unverified(self):
        with tempfile.TemporaryDirectory(prefix='aegis-dmg-synth-') as directory:
            root = Path(directory).resolve()
            subprocess.run(['git', 'init', '-q', str(root)], check=True)
            release = root / 'scripts/release'
            release.mkdir(parents=True)
            wrapper = release / 'macos-internal-dmg.sh'
            shutil.copy2(ROOT / 'scripts/release/macos-internal-dmg.sh', wrapper)
            subprocess.run(['git', '-C', str(root), 'add', '.'], check=True)
            subprocess.run(['git', '-C', str(root), '-c', 'user.name=T', '-c', 'user.email=t@example.invalid',
                            'commit', '-qm', 'init'], check=True)
            output = root / 'build'
            app = output / 'Aegis Browser.app'
            (app / 'Contents/MacOS').mkdir(parents=True)
            (app / 'Contents/Info.plist').touch()
            tools = root / 'tools'
            tools.mkdir()
            python = tools / 'python3'
            python.write_text('#!/bin/bash\nprintf "synth=%s actions=%s repo=%s\\n" "${AEGIS_SYNTHETIC_GITHUB_ENV:-}" "${GITHUB_ACTIONS:-}" "${GITHUB_REPOSITORY:-}"\n')
            python.chmod(0o700)
            base_env = {k: v for k, v in os.environ.items()
                        if not k.startswith('GITHUB_') and k != 'AEGIS_SYNTHETIC_GITHUB_ENV'}
            base_env.update(
                PATH=str(tools) + os.pathsep + os.environ['PATH'],
                AEGIS_MACOS_APP_ROOT=str(output),
                GITHUB_ACTIONS='true',
                GITHUB_RUN_ID='123',
                GITHUB_RUN_ATTEMPT='1',
            )
            # Missing GITHUB_REPOSITORY/GITHUB_EVENT_NAME/GITHUB_SHA must strip GITHUB_ACTIONS,
            # set synthetic flag, and keep GITHUB_REPOSITORY empty (never defaulting to fork or upstream).
            result = subprocess.run(
                ['bash', str(wrapper), '0.8.0', 'arm64'],
                env=dict(base_env, MACOS_OUTPUT_DIR=str(root / 'pkg-missing')),
                text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=10,
            )
            self.assertEqual(result.returncode, 0, result.stdout)
            self.assertEqual(result.stdout.splitlines()[0], 'synth=1 actions= repo=')
            # When all three canonical GitHub metadata variables are already supplied, keep GITHUB_ACTIONS intact.
            result_full = subprocess.run(
                ['bash', str(wrapper), '0.8.0', 'arm64'],
                env=dict(base_env, GITHUB_REPOSITORY='gcsagroup/aegis-browser',
                         GITHUB_EVENT_NAME='workflow_dispatch', GITHUB_SHA=SHA,
                         MACOS_OUTPUT_DIR=str(root / 'pkg-full')),
                text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=10,
            )
            self.assertEqual(result_full.returncode, 0, result_full.stdout)
            self.assertEqual(result_full.stdout.splitlines()[0], 'synth= actions=true repo=gcsagroup/aegis-browser')

    def test_wrappers_default_to_ad_hoc_only_outside_actions_and_fail_closed(self):
        with tempfile.TemporaryDirectory(prefix='aegis-dmg-wrappers-') as directory:
            root = Path(directory).resolve()
            subprocess.run(['git', 'init', '-q', str(root)], check=True)
            release = root / 'scripts/release'
            browser_scripts = root / 'apps/browser/scripts'
            release.mkdir(parents=True)
            browser_scripts.mkdir(parents=True)
            for name in ('macos-internal-dmg.sh', 'macos-rebuild-dmg.sh'):
                shutil.copy2(ROOT / 'scripts/release' / name, release / name)
            subprocess.run(['git', '-C', str(root), 'add', '.'], check=True)
            subprocess.run(['git', '-C', str(root), '-c', 'user.name=T', '-c', 'user.email=t@example.invalid',
                            'commit', '-qm', 'init'], check=True)
            app_root = root / 'build'
            (app_root / 'Aegis Browser.app/Contents/MacOS').mkdir(parents=True)
            (app_root / 'Aegis Browser.app/Contents/Info.plist').touch()
            src = root / 'chromium/src'
            (src / 'chrome').mkdir(parents=True)
            (src / 'chrome/BUILD.gn').touch()
            (src / 'build').mkdir()
            tools = root / 'tools'
            tools.mkdir()
            (tools / 'python3').write_text(
                '#!/bin/bash\nprintf "args=[%s] mode=%s synth=%s actions=%s\\n" '
                '"${2:-}${3:+ $3}" "${MACOS_SIGNING_MODE:-}" "${AEGIS_SYNTHETIC_GITHUB_ENV:-}" "${GITHUB_ACTIONS:-}"\n'
            )
            (tools / 'df').write_text(
                "#!/bin/bash\nprintf 'Filesystem 1024-blocks Used Available Capacity Mounted\\n"
                "fixture 99999999 0 99999999 0%% /\\n'\n"
            )
            for tool in ('gn', 'autoninja'):
                (tools / tool).write_text('#!/bin/bash\nexit 0\n')
            build_release = browser_scripts / 'build-release.sh'
            build_release.write_text('#!/bin/bash\nprintf "args=[%s] mode=%s\\n" "$*" "${MACOS_SIGNING_MODE:-}"\n')
            for script in (tools / 'python3', tools / 'df', tools / 'gn', tools / 'autoninja', build_release):
                script.chmod(0o700)

            stripped = {
                k: v for k, v in os.environ.items()
                if not k.startswith('GITHUB_') and k not in (
                    'RUNNER_ENVIRONMENT', 'AEGIS_SYNTHETIC_GITHUB_ENV',
                    'MACOS_SIGNING_MODE', 'AEGIS_MACOS_REHEARSAL_SIGNING_MODE',
                )
            }
            int_base = dict(stripped, PATH=f'{tools}:/usr/bin:/bin', AEGIS_MACOS_APP_ROOT=str(app_root))
            reb_base = {
                'HOME': str(root), 'PATH': f'{tools}:/usr/bin:/bin',
                'CHROMIUM_ROOT': str(src.parent), 'DEPOT_TOOLS_DIR': str(tools),
            }
            real_gha = {
                'GITHUB_ACTIONS': 'true',
                'GITHUB_REPOSITORY': 'gcsagroup/aegis-browser',
                'GITHUB_EVENT_NAME': 'workflow_dispatch',
                'GITHUB_SHA': SHA,
                'GITHUB_RUN_ID': '123',
                'GITHUB_RUN_ATTEMPT': '1',
                'RUNNER_ENVIRONMENT': 'self-hosted',
            }

            internal_cases = (
                ('local-empty', {}, 0, 'args=[package --local-ad-hoc] mode=ad-hoc synth=1 actions='),
                ('local-3-meta-only', {
                    'GITHUB_REPOSITORY': 'gcsagroup/aegis-browser',
                    'GITHUB_EVENT_NAME': 'workflow_dispatch',
                    'GITHUB_SHA': SHA,
                }, 0, 'args=[package] mode=ad-hoc synth= actions='),
                ('fork-rejected', {'GITHUB_REPOSITORY': 'quinn521/aegis-browser'}, 2,
                 'macOS internal DMG is limited to canonical upstream.'),
                ('local-actions-false', {'GITHUB_ACTIONS': 'false'}, 0,
                 'args=[package --local-ad-hoc] mode=ad-hoc synth=1 actions='),
                ('local-synthetic-flag', {'AEGIS_SYNTHETIC_GITHUB_ENV': '1'}, 0,
                 'args=[package --local-ad-hoc] mode=ad-hoc synth=1 actions='),
                ('local-explicit-devid', {'MACOS_SIGNING_MODE': 'developer-id'}, 0,
                 'args=[package] mode=developer-id synth=1 actions='),
                ('actions-default', real_gha, 0, 'args=[package] mode=developer-id synth= actions=true'),
                ('actions-ignores-rehearsal-var', {**real_gha, 'AEGIS_MACOS_REHEARSAL_SIGNING_MODE': 'ad-hoc'},
                 0, 'args=[package] mode=developer-id synth= actions=true'),
                ('actions-explicit-adhoc', {**real_gha, 'MACOS_SIGNING_MODE': 'ad-hoc'},
                 0, 'args=[package] mode=ad-hoc synth= actions=true'),
                ('actions-missing-repo-explicit-adhoc',
                 {'GITHUB_ACTIONS': 'true', 'GITHUB_RUN_ID': '123', 'MACOS_SIGNING_MODE': 'ad-hoc'},
                 0, 'args=[package] mode=ad-hoc synth=1 actions='),
                ('actions-missing-sha-no-downgrade', {k: v for k, v in real_gha.items() if k != 'GITHUB_SHA'},
                 0, 'args=[package] mode=developer-id synth=1 actions='),
                ('actions-missing-run-id-no-downgrade',
                 {k: v for k, v in real_gha.items() if k not in ('GITHUB_RUN_ID', 'RUNNER_ENVIRONMENT')},
                 0, 'args=[package] mode=developer-id synth= actions=true'),
                ('actions-zero-run-id-no-downgrade',
                 {**real_gha, 'GITHUB_RUN_ID': '0', 'RUNNER_ENVIRONMENT': ''},
                 0, 'args=[package] mode=developer-id synth= actions=true'),
                ('actions-zero-attempt-no-downgrade',
                 {**real_gha, 'GITHUB_RUN_ATTEMPT': '0', 'RUNNER_ENVIRONMENT': ''},
                 0, 'args=[package] mode=developer-id synth= actions=true'),
                ('actions-synthetic-flag-no-downgrade', {**real_gha, 'AEGIS_SYNTHETIC_GITHUB_ENV': '1'},
                 0, 'args=[package] mode=developer-id synth=1 actions=true'),
                ('actions-stripped-flag-with-run-id', {'GITHUB_RUN_ID': '123'},
                 0, 'args=[package] mode=developer-id synth=1 actions='),
                ('actions-stripped-flag-with-runner-env', {'RUNNER_ENVIRONMENT': 'self-hosted'},
                 0, 'args=[package] mode=developer-id synth=1 actions='),
                ('invalid-mode', {'MACOS_SIGNING_MODE': 'bogus'}, 2, 'Unsupported DMG signing mode: bogus'),
            )
            for idx, (label, extra, rc, expected) in enumerate(internal_cases):
                with self.subTest(internal=label):
                    env = dict(int_base, **extra, MACOS_OUTPUT_DIR=str(root / f'int-out-{idx}'))
                    res = subprocess.run(
                        ['/bin/bash', str(release / 'macos-internal-dmg.sh'), '0.8.0', 'arm64'],
                        env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10,
                    )
                    self.assertEqual(res.returncode, rc, res.stdout + res.stderr)
                    line = (res.stdout if rc == 0 else res.stderr).splitlines()[0]
                    self.assertEqual(line, expected)

            rebuild_cases = (
                ('local-empty', {}, 0, 'args=[--ad-hoc-dmg] mode=ad-hoc'),
                ('local-3-meta-only', {
                    'GITHUB_REPOSITORY': 'gcsagroup/aegis-browser',
                    'GITHUB_EVENT_NAME': 'workflow_dispatch',
                    'GITHUB_SHA': SHA,
                }, 0, 'args=[--ad-hoc-dmg] mode=ad-hoc'),
                ('fork-rejected', {'GITHUB_REPOSITORY': 'quinn521/aegis-browser'}, 2,
                 'macOS rebuild DMG is limited to canonical upstream.'),
                ('local-actions-false', {'GITHUB_ACTIONS': 'false'}, 0, 'args=[--ad-hoc-dmg] mode=ad-hoc'),
                ('local-explicit-devid', {'MACOS_SIGNING_MODE': 'developer-id'}, 0, 'args=[] mode=developer-id'),
                ('actions-default', real_gha, 0, 'args=[] mode='),
                ('actions-explicit-adhoc', {**real_gha, 'MACOS_SIGNING_MODE': 'ad-hoc'}, 0, 'args=[--ad-hoc-dmg] mode=ad-hoc'),
                ('actions-missing-sha-no-downgrade', {k: v for k, v in real_gha.items() if k != 'GITHUB_SHA'},
                 0, 'args=[] mode='),
                ('actions-missing-run-id-no-downgrade', {'GITHUB_ACTIONS': 'true'}, 0, 'args=[] mode='),
                ('actions-zero-run-id-no-downgrade', {'GITHUB_ACTIONS': 'true', 'GITHUB_RUN_ID': '0'}, 0, 'args=[] mode='),
                ('actions-synthetic-flag-no-downgrade', {**real_gha, 'AEGIS_SYNTHETIC_GITHUB_ENV': '1'}, 0, 'args=[] mode='),
                ('actions-stripped-flag-with-run-id', {'GITHUB_RUN_ID': '123'}, 0, 'args=[] mode='),
                ('actions-stripped-flag-with-runner-env', {'RUNNER_ENVIRONMENT': 'github-hosted'}, 0, 'args=[] mode='),
            )
            for label, extra, rc, expected in rebuild_cases:
                with self.subTest(rebuild=label):
                    res = subprocess.run(
                        ['/bin/bash', str(release / 'macos-rebuild-dmg.sh'), '0.8.0', 'arm64'],
                        env=dict(reb_base, **extra), text=True,
                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=10,
                    )
                    self.assertEqual(res.returncode, rc, res.stdout)
                    self.assertEqual(res.stdout.splitlines()[-1], expected)

            # Confirm incomplete Actions / local-explicit developer-id envs are rejected by provenance verification.
            for label, env_map, pattern in (
                ('local-explicit-devid', {
                    'AEGIS_SYNTHETIC_GITHUB_ENV': '1',
                    'GITHUB_REPOSITORY': 'gcsagroup/aegis-browser',
                    'GITHUB_SHA': SHA,
                }, 'Synthesized local GitHub'),
                ('actions-missing-sha', {
                    'AEGIS_SYNTHETIC_GITHUB_ENV': '1',
                    'GITHUB_RUN_ID': '123',
                    'GITHUB_RUN_ATTEMPT': '1',
                    'GITHUB_REPOSITORY': 'gcsagroup/aegis-browser',
                    'GITHUB_SHA': SHA,
                }, 'Synthesized local GitHub'),
                ('actions-zero-run-id', {**real_gha, 'GITHUB_RUN_ID': '0'}, 'GITHUB_RUN_ID'),
                ('actions-stripped-flag', {k: v for k, v in real_gha.items() if k != 'GITHUB_ACTIONS'},
                 'GitHub Actions workflow checkout'),
            ):
                with self.subTest(provenance=label):
                    with self.assertRaisesRegex(ValueError, pattern):
                        dmg.verify_github_actions_checkout_repository(
                            root, SHA, 'gcsagroup/aegis-browser', env_map, expected_root=root,
                        )

    def check_context(self, separate_product):
        # Execute a real Node verifier boundary from a real, separate Git
        # checkout. The fixture models source-root sensitivity without building
        # or signing an app, and does not claim full build-identity acceptance.
        with tempfile.TemporaryDirectory(prefix='aegis-verify-context-') as directory:
            root = Path(directory).resolve()
            product = root / 'product'
            verifier = product / 'apps/browser/scripts/write-build-identity.mjs'
            verifier.parent.mkdir(parents=True)
            verifier.write_text("""import {execFileSync} from 'node:child_process';
import {dirname, resolve} from 'node:path';
import {realpathSync} from 'node:fs';
import {fileURLToPath} from 'node:url';
const root = resolve(dirname(fileURLToPath(import.meta.url)), '../../..');
const out = process.argv[process.argv.indexOf('--out-dir') + 1];
if (!process.env.CHROMIUM_SRC || realpathSync(process.env.CHROMIUM_SRC) !== realpathSync(resolve(out, '../..'))) process.exit(42);
const sha = execFileSync('git', ['rev-parse', 'HEAD'], {cwd: root, encoding: 'utf8'}).trim();
console.log(JSON.stringify({verified:true, localCandidate:true, source:{root:{sha}}, checks:{patchLineageMatches:true, overlayMatches:true, gnArgsMatch:true}}));
""")
            subprocess.run(['git', 'init', '-q', str(product)], check=True)
            subprocess.run(['git', '-C', str(product), 'add', '.'], check=True)
            subprocess.run(['git', '-C', str(product), '-c', 'user.name=Fixture', '-c',
                            'user.email=fixture@example.invalid', 'commit', '-qm', 'fixture'], check=True)
            head = subprocess.check_output(['git', '-C', str(product), 'rev-parse', 'HEAD'], text=True).strip()
            src = root / 'chromium/src'
            (src / 'chrome').mkdir(parents=True)
            (src / 'chrome/BUILD.gn').touch()
            (src / 'build').mkdir()
            app = src / 'out/AegisRelease/GCSA Aegis.app'
            (app / 'Contents').mkdir(parents=True)
            (app / 'Contents/Info.plist').touch()
            (app.parent / '.aegis').mkdir()
            (app.parent / '.aegis/build-manifest.json').write_text('{}')
            env = environment(MACOS_EXPECTED_SOURCE_SHA=head)
            if separate_product:
                env['MACOS_PRODUCT_CHECKOUT'] = str(product)
                with patch.dict(os.environ, {'CHROMIUM_SRC': str(src)}):
                    report = dmg.verify_app_identity(app, env)
            else:
                unrelated = root / 'unrelated/src'
                unrelated.mkdir(parents=True)
                with patch.object(dmg, '__file__', str(product / 'scripts/release/macos-dmg.py')), \
                        patch.dict(os.environ, {'CHROMIUM_SRC': str(unrelated)}):
                    report = dmg.verify_app_identity(app, env)
            self.assertEqual(report['source']['root']['sha'], head)

    def test_verifier_belongs_to_selected_product_checkout(self):
        self.check_context(True)

    def test_verifier_uses_discovered_apps_chromium_not_ambient_root(self):
        self.check_context(False)

    def test_manual_x64_wrappers_reject_before_looking_for_a_checkout(self):
        for name in ('macos-rebuild-dmg.sh', 'macos-internal-dmg.sh'):
            with self.subTest(script=name):
                result = subprocess.run(['bash', str(ROOT / 'scripts/release' / name), '0.8.0', 'x64'],
                                        text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                        env=dict(os.environ, CHROMIUM_ROOT='/nonexistent/fixture'), timeout=10)
                self.assertEqual(result.returncode, 2, result.stdout)
                self.assertIn('arm64 only', result.stdout)

    def test_x64_request_is_rejected_during_admission(self):
        with self.assertRaisesRegex(dmg.DeliveryError, 'arm64'):
            dmg.normalize(environment(MACOS_ARCH='x64'))


class BuildLifecycleLockTests(unittest.TestCase):
    def exercise_rebuild(
        self,
        package_status,
        ad_hoc_cd=False,
        developer_id=False,
        stable_input=False,
        github_actions=False,
        extra_env=None,
    ):
        with tempfile.TemporaryDirectory(prefix='aegis-dmg-lock-') as directory:
            root = Path(directory).resolve()
            browser = root / 'apps/browser'
            release = root / 'scripts/release'
            depot = root / 'depot_tools'
            src = root / 'chromium/src'
            for path in (browser / 'scripts/ci', browser / 'args', release, depot,
                         src / 'chrome', src / 'build', src / 'buildtools/mac'):
                path.mkdir(parents=True, exist_ok=True)
            for relative in ('apps/browser/scripts/build-release.sh', 'apps/browser/scripts/common.sh',
                             'apps/browser/scripts/ci/android_cipd.py', 'scripts/release/macos-rebuild-dmg.sh'):
                shutil.copyfile(ROOT / relative, root / relative)
            (src / 'chrome/BUILD.gn').touch()
            (browser / 'args/aegis-release.gn').write_text('is_component_build=false\n')
            (depot / 'check-lock').write_text('''set -euo pipefail
lock="$FAKE_OUT/.aegis/build.lock"
[[ -d "$lock" ]] || exit 91
if mkdir "$lock" 2>/dev/null; then exit 92; fi
printf '%s\\n' "$1" >> "$FAKE_PHASE_LOG"
''')
            # Reuse the check in each mock's Bash process. The mkdir still
            # attempts to acquire the production script's real directory lock.
            scripts = {
                depot / 'gn': '#!/bin/bash\nsource "$FAKE_DEPOT/check-lock" gn\n',
                depot / 'autoninja': '''#!/bin/bash
set -euo pipefail
source "$FAKE_DEPOT/check-lock" compile
mkdir -p "$FAKE_OUT/Aegis Browser.app/Contents"
touch "$FAKE_OUT/Aegis Browser.app/Contents/Info.plist"
''',
                depot / 'node': '''#!/bin/bash
set -euo pipefail
for ((i=1; i<=$#; ++i)); do
  if [[ "${!i}" == --phase ]]; then
    ((++i)); source "$FAKE_DEPOT/check-lock" "${!i}"; break
  fi
done
''',
                depot / 'df': "#!/bin/bash\nprintf 'Filesystem 1024-blocks Used Available Capacity Mounted\\nfixture 99999999 0 99999999 0%% /\\n'\n",
                browser / 'scripts/verify-build-source.py': '''
import os
import subprocess
import sys
if sys.argv[1:] != ['--source', os.path.join(os.environ['CHROMIUM_ROOT'], 'src')]:
    raise SystemExit(95)
subprocess.run(['/bin/bash', '-c', 'source "$FAKE_DEPOT/check-lock" source'], check=True)
''',
                browser / 'scripts/verify-file-viewer-resources.py': '''
import os
import subprocess
import sys
out = os.environ['FAKE_OUT']
src = os.path.join(os.environ['CHROMIUM_ROOT'], 'src')
if sys.argv[1:] != ['--product', '--src', src, '--out', out, os.path.join(out, 'Aegis Browser.app')]:
    raise SystemExit(94)
subprocess.run(['/bin/bash', '-c', 'source "$FAKE_DEPOT/check-lock" resources'], check=True)
''',
                browser / 'scripts/sign-chromium-app.sh': '#!/bin/bash\nsource "$FAKE_DEPOT/check-lock" sign\n',
                release / 'macos-internal-dmg.sh': '''#!/bin/bash
set -euo pipefail
source "$FAKE_DEPOT/check-lock" package
[[ "$(cat "$FAKE_OUT/.aegis/build.lock/package-owner")" == "$AEGIS_MACOS_BUILD_LOCK_PID" ]]
kill -0 "$AEGIS_MACOS_BUILD_LOCK_PID"
[[ "${MACOS_SIGNING_MODE:-}" == "$FAKE_EXPECTED_SIGNING_MODE" ]] || exit 96
exit "$FAKE_PACKAGE_STATUS"
''',
            }
            for path, content in scripts.items():
                path.write_text(content)
                path.chmod(0o700)
            (src / 'buildtools/mac/gn').symlink_to(depot / 'gn')
            out = src / 'out/AegisRelease'
            log = root / 'phases'
            # Run the copied scripts with fixture tools and system utilities,
            # independent of the runner's Bash startup and package-manager PATH.
            env = {
                'HOME': str(root),
                'PATH': os.pathsep.join((str(depot), '/usr/bin', '/bin')),
                'CHROMIUM_ROOT': str(src.parent),
                'DEPOT_TOOLS_DIR': str(depot),
                'FAKE_OUT': str(out),
                'FAKE_DEPOT': str(depot),
                'FAKE_PHASE_LOG': str(log),
                'FAKE_PACKAGE_STATUS': str(package_status),
            }
            if github_actions:
                env.update(
                    GITHUB_ACTIONS='true',
                    GITHUB_REPOSITORY='gcsagroup/aegis-browser',
                    GITHUB_EVENT_NAME='workflow_dispatch',
                    GITHUB_SHA=SHA,
                    GITHUB_RUN_ID='123',
                    GITHUB_RUN_ATTEMPT='1',
                    RUNNER_ENVIRONMENT='self-hosted',
                )
            if developer_id:
                env['MACOS_SIGNING_MODE'] = 'developer-id'
            if extra_env:
                env.update(extra_env)
            in_actions = (
                env.get('GITHUB_ACTIONS') == 'true'
                or bool(env.get('GITHUB_RUN_ID'))
                or bool(env.get('GITHUB_RUN_ATTEMPT'))
                or env.get('RUNNER_ENVIRONMENT') in ('github-hosted', 'self-hosted')
            )
            effective_mode = (
                'ad-hoc' if ad_hoc_cd
                else (env.get('MACOS_SIGNING_MODE') or ('developer-id' if in_actions else 'ad-hoc'))
            )
            env['FAKE_EXPECTED_SIGNING_MODE'] = effective_mode
            expects_developer_id = not stable_input and effective_mode == 'developer-id'
            if expects_developer_id:
                shutil.copyfile(ROOT / 'scripts/release/macos-developer-id.py', release / 'macos-developer-id.py')
                fingerprint = FINGERPRINT
                public_name = DEVELOPER_ID
                keychain = root / 'job.keychain-db'
                keychain.touch()
                env.update(AEGIS_MACOS_SIGNING_KEYCHAIN=str(keychain),
                           AEGIS_MACOS_DEVELOPER_ID=public_name)
                security = depot / 'security'
                security.write_text(f'#!/bin/bash\n[[ "$5" == "{keychain}" ]] || exit 90\n'
                                    f"echo '  1) {fingerprint} \"{public_name}\"'\n")
                security.chmod(0o700)
                signer = browser / 'scripts/sign-chromium-app.sh'
                signer.write_text(signer.read_text() + f'[[ "$3" == "{fingerprint}" ]] || exit 93\n')
            command = ['/bin/bash', str(release / 'macos-rebuild-dmg.sh'), '0.8.0', 'arm64']
            if ad_hoc_cd:
                command.append('--ad-hoc-cd')
            if stable_input:
                command = ['/bin/bash', str(browser / 'scripts/build-release.sh'), '--stable-input']
                env.update(GITHUB_REPOSITORY='gcsagroup/aegis-browser', GITHUB_REF='refs/heads/main',
                           GITHUB_REF_PROTECTED='true', MACOS_SIGNING_MODE='developer-id')
            try:
                result = subprocess.run(
                    command,
                    env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    timeout=20,
                )
            except subprocess.TimeoutExpired as error:
                completed = log.read_text().splitlines() if log.exists() else []
                output = (error.stdout or b'').decode('utf-8', errors='replace')
                self.fail(f'Build lock fixture exceeded {error.timeout}s for package status '
                          f'{package_status}; completed lock checks: {completed}\n{output}')
            self.assertEqual(result.returncode, package_status, result.stdout)
            phases = ['source', 'gn', 'begin', 'compile', 'resources']
            if platform.system() == 'Darwin' and expects_developer_id:
                phases.append('sign')
            phases.append('finalize')
            if not stable_input:
                phases.append('package')
            self.assertEqual(log.read_text().splitlines(), phases)
            self.assertFalse((out / '.aegis/build.lock').exists())

    def test_rebuild_keeps_one_exclusive_lock_from_gn_through_package(self):
        with tempfile.TemporaryDirectory(prefix='aegis-dmg-ambient-') as directory:
            ambient = Path(directory)
            uname = ambient / 'uname'
            uname.write_text('#!/bin/bash\n: > "${0%/*}/uname-invoked"\nexit 87\n')
            uname.chmod(0o700)
            with patch.dict(os.environ, {'PATH': str(ambient) + os.pathsep + os.environ['PATH']}):
                self.exercise_rebuild(0, github_actions=True)
            self.assertFalse((ambient / 'uname-invoked').exists())

    def test_local_non_actions_rebuild_defaults_to_ad_hoc_and_releases_lock(self):
        self.exercise_rebuild(0)
        self.exercise_rebuild(23)

    def test_actions_rebuild_allows_explicit_ad_hoc_override(self):
        self.exercise_rebuild(0, github_actions=True, extra_env={'MACOS_SIGNING_MODE': 'ad-hoc'})

    def test_incomplete_actions_rebuild_does_not_silently_downgrade_to_ad_hoc(self):
        self.exercise_rebuild(0, extra_env={'GITHUB_ACTIONS': 'true', 'GITHUB_RUN_ID': '0'})

    @unittest.skipUnless(platform.system() == 'Darwin', 'macOS fixed signing only')
    def test_ad_hoc_cd_packages_without_the_fixed_certificate(self):
        self.exercise_rebuild(0, ad_hoc_cd=True)

    def test_stable_input_build_needs_no_signing_material(self):
        self.exercise_rebuild(0, stable_input=True)

    @unittest.skipUnless(platform.system() == 'Darwin', 'macOS signing only')
    def test_developer_id_rebuild_passes_verified_fingerprint_before_package(self):
        self.exercise_rebuild(0, developer_id=True)

    def test_failed_package_releases_the_original_build_lock(self):
        with tempfile.TemporaryDirectory(prefix='aegis-dmg-ambient-') as directory:
            startup = Path(directory) / 'bash-env'
            startup.write_text('printf "Unexpected ambient Bash startup\\n" >&2\nexit 86\n')
            with patch.dict(os.environ, {'BASH_ENV': str(startup)}):
                self.exercise_rebuild(23, github_actions=True)


class WorkflowContractTests(unittest.TestCase):
    def test_delivery_workflow_keeps_self_hosted_runner_and_access_tests(self):
        text = (ROOT / '.github/workflows/macos-delivery.yml').read_text()
        self.assertNotIn('macos-26', text)
        self.assertNotIn('notarytool', text)
        self.assertIn('macos-access-tests.sh', text)
        self.assertIn('AEGIS_IOS_RUNNER_LABEL', text)
        self.assertNotIn('secrets: inherit', text)
        self.assertIn('Internal DMG', text)
        self.assertIn('macos-internal-dmg.sh', text)
        self.assertIn('macos-rebuild-dmg.sh', text)
        self.assertIn('Rebuild DMG', text)
        self.assertNotIn('macos-operator.mjs --context bot-dmg', text)
        self.assertIn('macos-operator.mjs --context delivery', text)
        self.assertIn('macos-operator.mjs --context access-test', text)
        self.assertIn('\n  fork-access-admission:\n', text)
        self.assertNotIn('approved_source_sha', text)
        self.assertNotIn('controller_run_id', text)
        self.assertFalse((ROOT / '.github/workflows/macos-delivery-bot.yml').exists())
        self.assertFalse((ROOT / '.github/workflows/macos-dmg.yml').exists())

    def test_fork_access_admission_publishes_attempt_from_admit_step(self):
        workflow = (ROOT / '.github/workflows/macos-delivery.yml').read_text()
        fork_admission = workflow.split('\n  fork-access-admission:\n', 1)[1].split('\n  access-tests:\n', 1)[0]
        self.assertIn('attempt: ${{ steps.admit.outputs.attempt }}', fork_admission)
        self.assertNotIn('attempt: ${{ github.run_attempt }}', fork_admission)
        before_admit, admit_step = fork_admission.split('\n      - id: admit\n', 1)
        self.assertNotIn('attempt=', before_admit)
        operator_pos = admit_step.find('node scripts/ci/macos-operator.mjs --context access-test')
        self.assertGreaterEqual(operator_pos, 0)
        attempt_match = re.search(
            r"printf\s+'attempt=%s\\n'\s+\"\$GITHUB_RUN_ATTEMPT\"\s+>>\s+\"\$GITHUB_OUTPUT\"",
            admit_step,
        )
        self.assertIsNotNone(attempt_match)
        self.assertGreater(attempt_match.start(), operator_pos)

    def test_access_tests_requires_matching_admission_and_never_uses_backup_runner(self):
        workflow = (ROOT / '.github/workflows/macos-delivery.yml').read_text()
        job = workflow.split('\n  access-tests:\n', 1)[1].split('\n  package:\n', 1)[0]
        condition = re.search(r'^    if: \$\{\{ (.+) \}\}$', job, re.M)[1]
        runner_expr = re.search(r'^    runs-on: \$\{\{ (.+) \}\}$', job, re.M)[1]
        self.assertNotIn('vars.AEGIS_MACOS_RUNNER_LABEL', runner_expr)
        self.assertNotIn('vars.AEGIS_IOS_RUNNER_LABEL', runner_expr)

        def evaluate(node):
            if isinstance(node, ast.Constant):
                return node.value
            if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
                return not evaluate(node.operand)
            if isinstance(node, ast.BoolOp):
                values = [evaluate(value) for value in node.values]
                return all(values) if isinstance(node.op, ast.And) else any(values)
            if isinstance(node, ast.Compare) and len(node.ops) == 1:
                left, right = evaluate(node.left), evaluate(node.comparators[0])
                if isinstance(node.ops[0], ast.Eq):
                    return left == right
                if isinstance(node.ops[0], ast.NotEq):
                    return left != right
            self.fail(f'Unsupported workflow condition: {ast.dump(node)}')

        for repository in ('gcsagroup/aegis-browser', 'quinn521/aegis-browser', 'other/aegis-browser'):
            for operation in ('Access tests', 'Package DMG', 'Internal DMG', 'Rebuild DMG'):
                for ref in ('refs/heads/main', 'refs/heads/develop', 'refs/heads/feature'):
                    for up_adm in ('success', 'failure', 'skipped'):
                        for fork_adm in ('success', 'failure', 'skipped'):
                            for run_attempt in ('1', '2'):
                                for fork_attempt in (None, '', '1', '2'):
                                    with self.subTest(repository=repository, operation=operation, ref=ref,
                                                      up_adm=up_adm, fork_adm=fork_adm,
                                                      run_attempt=run_attempt, fork_attempt=fork_attempt):
                                        expression = condition.replace('!cancelled()', 'True')
                                        for key, value in {
                                            'github.event_name': 'workflow_dispatch',
                                            'github.repository': repository,
                                            'github.ref': ref,
                                            'github.run_attempt': run_attempt,
                                            'inputs.operation': operation,
                                            'needs.admission.result': up_adm,
                                            'needs.fork-access-admission.result': fork_adm,
                                            'needs.fork-access-admission.outputs.attempt': fork_attempt,
                                        }.items():
                                            expression = expression.replace(key, repr(value))
                                        expression = expression.replace('&&', ' and ').replace('||', ' or ')
                                        permitted = (
                                            (repository == 'gcsagroup/aegis-browser' and up_adm == 'success' and operation != 'Rebuild DMG')
                                            or (repository == 'quinn521/aegis-browser' and fork_adm == 'success'
                                                and operation == 'Access tests' and ref in ('refs/heads/main', 'refs/heads/develop')
                                                and fork_attempt == run_attempt)
                                        )
                                        self.assertEqual(evaluate(ast.parse(expression, mode='eval').body), permitted)

    def test_package_requires_explicit_not_cancelled_and_upstream_success(self):
        workflow = (ROOT / '.github/workflows/macos-delivery.yml').read_text()
        job = workflow.split('\n  package:\n', 1)[1].split('\n  internal-dmg:\n', 1)[0]
        condition = re.search(r'^    if: \$\{\{ (.+) \}\}$', job, re.M)[1]
        # Upstream Package DMG skips fork-access-admission (needed by access-tests);
        # an explicit !cancelled() avoids implicit transitive success() skipping package.
        self.assertIn('!cancelled()', condition)
        self.assertNotIn('always()', condition)
        self.assertNotIn('success()', condition)
        self.assertNotIn('failure()', condition)

        def evaluate(node):
            if isinstance(node, ast.Constant):
                return node.value
            if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
                return not evaluate(node.operand)
            if isinstance(node, ast.BoolOp):
                values = [evaluate(value) for value in node.values]
                return all(values) if isinstance(node.op, ast.And) else any(values)
            if isinstance(node, ast.Compare) and len(node.ops) == 1:
                left, right = evaluate(node.left), evaluate(node.comparators[0])
                if isinstance(node.ops[0], ast.Eq):
                    return left == right
                if isinstance(node.ops[0], ast.NotEq):
                    return left != right
            self.fail(f'Unsupported workflow condition: {ast.dump(node)}')

        for cancelled in (False, True):
            for event in ('workflow_dispatch', 'push'):
                for repository in ('gcsagroup/aegis-browser', 'quinn521/aegis-browser', 'other/aegis-browser'):
                    for admission in ('success', 'failure', 'cancelled', 'skipped'):
                        for access in ('success', 'failure', 'cancelled', 'skipped'):
                            for operation in ('package', 'access', ''):
                                with self.subTest(
                                    cancelled=cancelled, event=event, repository=repository,
                                    admission=admission, access=access, operation=operation,
                                ):
                                    expression = condition
                                    for key, value in {
                                        'cancelled()': cancelled,
                                        'github.event_name': event,
                                        'github.repository': repository,
                                        'needs.admission.result': admission,
                                        'needs.access-tests.result': access,
                                        'needs.admission.outputs.operation': operation,
                                    }.items():
                                        expression = expression.replace(key, repr(value))
                                    expression = re.sub(r'!(?!=)', 'not ', expression)
                                    expression = expression.replace('&&', ' and ').replace('||', ' or ')
                                    permitted = (
                                        not cancelled
                                        and event == 'workflow_dispatch'
                                        and repository == 'gcsagroup/aegis-browser'
                                        and admission == 'success'
                                        and access == 'success'
                                        and operation == 'package'
                                    )
                                    self.assertEqual(evaluate(ast.parse(expression, mode='eval').body), permitted)

    def test_internal_dmg_requires_access_success_except_explicit_rebuild_skip(self):
        workflow = (ROOT / '.github/workflows/macos-delivery.yml').read_text()
        job = workflow.split('\n  internal-dmg:\n', 1)[1]
        condition = re.search(r'^    if: \$\{\{ (.+) \}\}$', job, re.M)[1]

        def evaluate(node):
            if isinstance(node, ast.Constant):
                return node.value
            if isinstance(node, ast.BoolOp):
                values = [evaluate(value) for value in node.values]
                return all(values) if isinstance(node.op, ast.And) else any(values)
            if isinstance(node, ast.Compare) and len(node.ops) == 1 and isinstance(node.ops[0], ast.Eq):
                return evaluate(node.left) == evaluate(node.comparators[0])
            self.fail(f'Unsupported workflow condition: {ast.dump(node)}')

        for repository in ('gcsagroup/aegis-browser', 'quinn521/aegis-browser'):
            for operation in ('Internal DMG', 'Rebuild DMG', 'Access tests'):
                for access in ('success', 'failure', 'cancelled', 'skipped'):
                    for admission in ('success', 'failure'):
                        for event in ('workflow_dispatch', 'push'):
                            with self.subTest(repository=repository, operation=operation, access=access,
                                              admission=admission, event=event):
                                expression = condition.replace('always()', 'True')
                                for key, value in {
                                    'github.repository': repository,
                                    'inputs.operation': operation, 'needs.access-tests.result': access,
                                    'needs.admission.result': admission, 'github.event_name': event,
                                }.items():
                                    expression = expression.replace(key, repr(value))
                                expression = expression.replace('&&', ' and ').replace('||', ' or ')
                                permitted = (repository == 'gcsagroup/aegis-browser' and
                                    event == 'workflow_dispatch' and admission == 'success' and
                                    (operation == 'Internal DMG' and access == 'success' or
                                     operation == 'Rebuild DMG' and access in ('success', 'skipped')))
                                self.assertEqual(evaluate(ast.parse(expression, mode='eval').body), permitted)


if __name__ == '__main__':
    unittest.main()
