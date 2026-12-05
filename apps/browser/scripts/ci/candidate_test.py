"""验证版本、补丁、平台隔离和产物验收约束。"""
import importlib.util
import inspect
import io
import json
import re
import shlex
import stat
from pathlib import Path
from types import SimpleNamespace
import subprocess
import sys
import tempfile
import time
import unittest
import runpy
from unittest.mock import DEFAULT, Mock, call, patch

spec = importlib.util.spec_from_file_location('candidate', Path(__file__).with_name('candidate.py'))
ci = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ci)

_FAST_GIT_TEMP = None
_ORIGINAL_MODULE_PATH = None


def _resolve_darwin_native_git():
    try:
        found = subprocess.check_output(['xcrun', '--find', 'git'], text=True, stderr=subprocess.DEVNULL).strip()
        if found and Path(found).is_file() and ci.os.access(found, ci.os.X_OK):
            return found
    except (OSError, subprocess.SubprocessError):
        pass
    for candidate in ('/Applications/Xcode.app/Contents/Developer/usr/bin/git',
                      '/Library/Developer/CommandLineTools/usr/bin/git'):
        if Path(candidate).is_file() and ci.os.access(candidate, ci.os.X_OK):
            return candidate
    return None


def setUpModule():
    global _FAST_GIT_TEMP, _ORIGINAL_MODULE_PATH
    if sys.platform != 'darwin':
        return
    found = _resolve_darwin_native_git()
    if not found:
        return
    _FAST_GIT_TEMP = tempfile.TemporaryDirectory(prefix='aegis-fast-git-')
    bin_dir = Path(_FAST_GIT_TEMP.name)
    bin_dir.chmod(0o700)
    (bin_dir / 'git').symlink_to(found)
    _ORIGINAL_MODULE_PATH = ci.os.environ.get('PATH')
    ci.os.environ['PATH'] = f'{bin_dir}{ci.os.pathsep}{_ORIGINAL_MODULE_PATH}' if _ORIGINAL_MODULE_PATH else str(bin_dir)


def tearDownModule():
    global _FAST_GIT_TEMP, _ORIGINAL_MODULE_PATH
    if _ORIGINAL_MODULE_PATH is not None:
        ci.os.environ['PATH'] = _ORIGINAL_MODULE_PATH
        _ORIGINAL_MODULE_PATH = None
    elif _FAST_GIT_TEMP is not None:
        ci.os.environ.pop('PATH', None)
    if _FAST_GIT_TEMP is not None:
        _FAST_GIT_TEMP.cleanup()
        _FAST_GIT_TEMP = None


class CandidateTests(unittest.TestCase):
    def android_config(self, root, source, **options):
        path = root / 'runner.json'
        ci.write_json(path, {'sourceRoot': str(source), **options})
        path.chmod(0o644)
        return str(path)

    @unittest.skipUnless(ci.os.name == 'posix', 'Android site flock')
    def test_single_account_candidate_uses_the_existing_counter_and_reaches_acceptance(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            site, evidence = root / 'site', root / 'evidence'
            src = site / 'src'
            formal = src / 'out/AegisAndroid'
            out = src / 'out/AegisAndroidCandidate'
            coordination = site / ('.aegis-producer-site-' + 'a' * 32)
            for path in (site, src, out.parent, coordination):
                path.mkdir(mode=0o755)
                path.chmod(0o755)
            lease = site / '.aegis-cipd.lock'
            (src / 'BUILD.gn').touch()
            (site / '.gclient').touch()
            config = self.android_config(root, src, acceptanceCommand=[str(Path(sys.executable).resolve())])
            wrong_site = root / 'other'
            (wrong_site / 'src').mkdir(parents=True)
            (wrong_site / '.gclient').touch()
            ci.write_json(evidence / 'upstream/latest.json', {})
            commit, chromium_tree, v8_tree = 'a' * 40, 'b' * 40, 'c' * 40

            def git(repo, *args):
                if args[0] == 'status':
                    return ''
                if args[0] == 'rev-parse' and args[-1] == 'HEAD^{tree}':
                    return v8_tree if repo.name == 'v8' else chromium_tree
                return commit

            def run(command, cwd, log, *_args, **_options):
                self.assertEqual(cwd, src)
                if log.name in ('gn.log', 'build.log'):
                    self.assertIn(out, command)
                if log.name == 'build.log':
                    self.assertEqual(command[-2:], ['chrome_public_apk', 'aegis_agent_core_unittests'])
                    (out / 'apks').mkdir()
                    (out / 'apks/ChromePublic.apk').write_bytes(b'candidate fixture')
                if log.name == 'acceptance.log':
                    log.write_text('fixture acceptance')
                    baseline = json.loads((evidence / 'feature-baseline.json').read_bytes())
                    ci.write_json(evidence / 'acceptance.json', {
                        **baseline, 'runId': 'local-1', 'artifactSha256': ci.sha256(evidence / 'candidate.apk'),
                        'checks': dict.fromkeys(ci.REQUIRED_CHECKS, 'passed'), 'evidenceFiles': [log.name]})

            with (patch.dict(ci.os.environ, {'CHROMIUM_ROOT': str(site),
                                            'AEGIS_CI_CONFIG': config,
                                            'AEGIS_ANDROID_PRIVATE_BUILD_ROOT': str(root / 'unused')}, clear=True),
                  patch.object(ci, 'product_status', return_value=''),
                  patch.object(ci, 'git', side_effect=git),
                  patch.object(ci.contract, 'load', return_value=({'features': []}, 'digest')),
                  patch.object(ci.contract, 'validate_version', return_value=('1.0.0.8', 8)) as number,
                  patch.object(ci.contract, 'validate_features'),
                  patch.object(ci.platform, 'system', return_value='Linux'),
                  patch.object(ci.platform, 'machine', return_value='x86_64'),
                  patch.object(ci, 'candidate_pin', return_value=({'commit': commit}, root)),
                  patch.object(ci, 'verify_repository_indexes'),
                  patch.object(ci, 'apply_if_base') as apply,
                  patch.object(ci, 'verify_tree', side_effect=[chromium_tree, v8_tree]),
                  patch.object(ci, 'run', side_effect=run) as invoke,
                  patch.object(ci.shutil, 'disk_usage', return_value=SimpleNamespace(free=200 * 1024**3))):
                with (patch.dict(ci.os.environ, {'CHROMIUM_ROOT': str(wrong_site)}),
                      self.assertRaisesRegex(ValueError, 'physical Android checkout and its original site')):
                    ci.build('android', evidence)
                self.assertFalse((wrong_site / '.aegis-cipd.lock').exists())
                Path(config).chmod(0o664)
                with self.assertRaisesRegex(ValueError, 'protected root- or builder-owned file'):
                    ci.build('android', evidence)
                Path(config).chmod(0o644)
                with self.assertRaisesRegex(ValueError, 'original private Android site coordination'):
                    ci.build('android', evidence)
                self.assertFalse(lease.exists())

                coordination.chmod(0o700)
                out.parent.chmod(0o775)
                with self.assertRaisesRegex(ValueError, f'^Untrusted legacy Android output.*: {re.escape(str(out.parent))}$'):
                    ci.build('android', evidence)
                self.assertFalse(out.exists())
                number.assert_not_called()
                apply.assert_not_called()
                invoke.assert_not_called()

                out.parent.chmod(0o755)
                previous_source = site / 'previous-src'

                def rotate_after_config(*_):
                    src.rename(previous_source)
                    src.mkdir(mode=0o755)
                    return {'commit': commit}, root

                try:
                    with (patch.object(ci, 'candidate_pin', side_effect=rotate_after_config),
                          self.assertRaisesRegex(ValueError, 'configured site and active source')):
                        ci.build('android', evidence)
                finally:
                    src.rmdir()
                    previous_source.rename(src)
                number.assert_not_called()
                apply.assert_not_called()
                invoke.assert_not_called()

                counter = formal / '.aegis-ci/build-number.json'
                formal.mkdir(mode=0o755)
                counter.parent.mkdir(mode=0o755)
                ci.write_json(counter, {'number': 7})
                counter.chmod(0o644)
                (formal / 'apks').mkdir()
                (formal / 'apks/ChromePublic.apk').write_bytes(b'formal fixture')
                (formal / 'build.ninja').write_text('formal graph')
                (formal / 'args.gn').write_text('formal args')
                ci.build('android', evidence)
                self.assertEqual(number.call_args.args[2], 7)
                self.assertEqual(json.loads(counter.read_bytes())['number'], 8)
                self.assertEqual(stat.S_IMODE(lease.stat().st_mode), 0o644)
                self.assertEqual(stat.S_IMODE((out / 'args.gn').stat().st_mode), 0o644)
                self.assertFalse((coordination / 'android-build-counter.json').exists())
                self.assertEqual([row.args[2].name for row in invoke.call_args_list],
                                 ['gn.log', 'build.log', 'acceptance.log'])
                result = json.loads((evidence / 'result.json').read_bytes())
                self.assertEqual(result['status'], 'candidate_validated')
                self.assertEqual(result['artifactSha256'], ci.sha256(evidence / 'candidate.apk'))
                self.assertEqual((evidence / 'candidate.apk').read_bytes(), b'candidate fixture')
                self.assertEqual((formal / 'apks/ChromePublic.apk').read_bytes(), b'formal fixture')
                self.assertEqual((formal / 'build.ninja').read_text(), 'formal graph')
                self.assertEqual((formal / 'args.gn').read_text(), 'formal args')
                self.assertIn('use_siso = false', (out / 'args.gn').read_text())

    @unittest.skipUnless(ci.os.name == 'posix', 'Android candidate subprocess environment')
    def test_android_build_tools_preserve_the_private_python_payload(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            source = root / 'private/src'
            gn = source / 'buildtools/linux64/gn'
            ninja = source / 'third_party/ninja/ninja'
            hostile = root / 'hostile-gn'
            foreign = root / 'foreign/linux64/gn'
            foreign.parent.mkdir(parents=True)
            foreign.write_text('#!/bin/sh\ntouch "$HOSTILE_GN_USED"\nexit 99\n')
            foreign.chmod(0o755)
            probe = root / 'probe.py'
            probe.write_text("""\
import os
import sys
sys.path.insert(0, sys.argv[1])
import sealed_tool_probe
assert sealed_tool_probe.VALUE == 486
assert os.environ['AEGIS_CHROMIUM_SITE_LOCK_MODE'] == 'exclusive'
os.fstat(int(os.environ['AEGIS_CHROMIUM_SITE_LOCK_FD']))
print(os.environ['CHROMIUM_BUILDTOOLS_PATH'])
print(os.environ.get('PYTHONDONTWRITEBYTECODE'))
""")
            for tool, args in ((gn, ['gen', root / 'out']), (ninja, ['-C', root / 'out'])):
                with self.subTest(tool=tool.name):
                    payload = source / 'third_party/cpython3/host' / tool.name
                    payload.mkdir(parents=True)
                    module = payload / 'sealed_tool_probe.py'
                    module.write_bytes(b'VALUE = 486\n')
                    tool.parent.mkdir(parents=True, exist_ok=True)
                    launcher = shlex.join([sys.executable, '-S', str(probe), str(payload)])
                    tool.write_text(f'#!/bin/sh\nexec {launcher}\n')
                    tool.chmod(0o755)
                    log = root / f'{tool.name}.log'
                    with ((root / 'lease').open('w') as lease,
                          patch.dict(ci.os.environ, {'CHROMIUM_BUILDTOOLS_PATH': str(foreign.parent.parent),
                                                    'HOSTILE_GN_USED': str(hostile)})):
                        ci.os.environ.pop('PYTHONDONTWRITEBYTECODE', None)
                        ci.os.environ.pop('PYTHONPYCACHEPREFIX', None)
                        ci.run([tool, *args], source, log, root, 0, site_fd=lease.fileno())
                    self.assertEqual(sorted(path.name for path in payload.iterdir()), [module.name])
                    self.assertEqual(module.read_bytes(), b'VALUE = 486\n')
                    self.assertEqual(log.read_text().splitlines(), [str(source / 'buildtools'), '1'])
            self.assertFalse(hostile.exists())

    @unittest.skipUnless(ci.os.name == 'posix', 'Android candidate subprocess lock')
    def test_build_child_retains_site_lock_after_driver_exit(self):
        self.check_child_lease('build')

    @unittest.skipUnless(ci.os.name == 'posix', 'Android git am subprocess lock')
    def test_git_am_retains_site_lock_after_driver_exit(self):
        self.check_child_lease('patch')

    def check_child_lease(self, operation):
        import fcntl

        with tempfile.TemporaryDirectory(prefix='candidate lock ') as directory:
            site = Path(directory).resolve()
            active, release = site / 'active', site / 'release'
            worker = site / 'worker.py'
            worker.write_text("""from pathlib import Path
import time
site = Path(__file__).resolve().parent
(site / 'active').touch()
deadline = time.monotonic() + 20
while not (site / 'release').is_file() and time.monotonic() < deadline:
    time.sleep(.02)
""")
            if operation == 'patch':
                repo, patches = site / 'src', site / 'patches'
                repo.mkdir()
                patches.mkdir()
                def git(*args):
                    return ci.git(repo, *args)
                git('init', '-q')
                git('config', 'user.name', 'Fixture')
                git('config', 'user.email', 'test@example.invalid')
                git('config', 'commit.gpgSign', 'false')
                git('commit', '--allow-empty', '-qm', 'base')
                base = git('rev-parse', 'HEAD')
                (repo / 'file').write_text('fixture\n')
                git('add', 'file')
                git('commit', '-qm', 'patch')
                (patches / 'fixture.patch').write_text(git('format-patch', '-1', '--stdout') + '\n')
                (patches / 'series').write_text('fixture.patch\n')
                git('checkout', '-q', '--detach', base)
                hooks = site / 'hooks'
                hooks.mkdir()
                hook = hooks / 'pre-applypatch'
                hook.write_text('#!/bin/sh\nexec ' + shlex.join([sys.executable, str(worker)]) + '\n')
                hook.chmod(0o755)
                git('config', 'core.hooksPath', str(hooks))
            driver = subprocess.Popen([sys.executable, '-IB', '-c', """import runpy, sys
from pathlib import Path
candidate = runpy.run_path(sys.argv[1])
site = Path.cwd()
with candidate['candidate_checkout'](site / '.aegis-ci-lock', True) as fd:
    if sys.argv[2] == 'patch':
        src = site / 'src'
        base = candidate['git'](src, 'rev-parse', 'HEAD')
        candidate['apply_if_base'](src, base, site / 'patches', site / 'patch.log', site_fd=fd)
    else:
        candidate['run']([sys.executable, site / 'worker.py'], site, site / 'worker.log', site, 0, site_fd=fd)
""", ci.__file__, operation], cwd=site)
            try:
                deadline = time.monotonic() + 10
                while not active.exists() and driver.poll() is None and time.monotonic() < deadline:
                    time.sleep(.02)
                self.assertTrue(active.exists())
                driver.kill()
                driver.wait(timeout=10)
                with (site / '.aegis-cipd.lock').open('r+') as lock:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    release.touch()
                    deadline = time.monotonic() + 10
                    while True:
                        try:
                            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                            break
                        except BlockingIOError:
                            if time.monotonic() >= deadline:
                                self.fail('finished child retained the site lock')
                            time.sleep(.02)
            finally:
                release.touch()
                if driver.poll() is None:
                    driver.kill()
                    driver.wait(timeout=10)

    @unittest.skipUnless(ci.os.name == 'posix', 'Android site lock')
    def test_retained_delivery_prevents_candidate_patching(self):
        with tempfile.TemporaryDirectory() as directory:
            site = Path(directory)
            output = site / 'src/out/AegisAndroidDelivery-41-1'
            output.mkdir(parents=True)
            owner = output / '.aegis-build-owner'
            owner.write_text('41\n' + 'a' * 40 + '\n')
            lock = site / '.aegis-ci-lock'
            with ci.candidate_checkout(lock, True):
                self.assertTrue(lock.is_dir())
            owner.rename(output / '.aegis-producer')
            with self.assertRaisesRegex(ValueError, 'delivery run 41'), ci.candidate_checkout(lock, True):
                self.fail('candidate acquired a reserved checkout')
            self.assertFalse(lock.exists())

    @unittest.skipUnless(ci.os.name == 'posix', 'POSIX site locking')
    def test_candidate_uses_the_configured_site_for_a_source_override(self):
        import fcntl

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            site, mounted = root / 'registered', root / 'mounts/src'
            (site / 'src').mkdir(parents=True)
            mounted.mkdir(parents=True)
            (mounted.parent / '.gclient').touch()
            with patch.dict(ci.os.environ, {'CHROMIUM_ROOT': str(site)}):
                registered = ci.android_candidate_site(mounted)
            self.assertEqual(registered, site)
            lock = registered / '.aegis-ci-lock'
            with (site / '.aegis-cipd.lock').open('w+') as held:
                fcntl.flock(held, fcntl.LOCK_EX)
                with self.assertRaises(BlockingIOError), ci.candidate_checkout(lock, True, source=mounted):
                    self.fail('candidate ignored the registered lock')
            with self.assertRaisesRegex(ValueError, 'registered CIPD source'), ci.candidate_checkout(lock, True, source=mounted):
                self.fail('candidate accepted an unrelated checkout')
            self.assertFalse((mounted.parent / '.aegis-cipd.lock').exists())

    def test_mounted_solution_requires_its_registered_root(self):
        source = Path('/mnt/candidate source')
        mountinfo = b'38 29 8:1 /src /mnt/candidate\\040source rw - ext4 /dev/root rw\n'
        with (patch.dict(ci.os.environ, {}, clear=True), patch.object(sys, 'platform', 'linux'),
              patch.object(Path, 'open', return_value=io.BytesIO(mountinfo)),
              self.assertRaisesRegex(ValueError, 'CHROMIUM_ROOT')):
            ci.android_candidate_site(source)

    def test_android_checks_registered_output_before_patching(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            site, alias, evidence = root / 'site', root / 'alias', root / 'evidence'
            alias.mkdir()
            (alias / 'BUILD.gn').touch()
            lock = site / 'src/out/AegisAndroid/.aegis/build.lock'
            lock.mkdir(parents=True)
            site.chmod(0o755)
            (site / '.gclient').touch()
            ci.write_json(evidence / 'upstream/latest.json', {})
            config = self.android_config(root, site / 'src')
            (site / 'src/BUILD.gn').touch()
            with (patch.dict(ci.os.environ, {'CHROMIUM_ROOT': str(site), 'AEGIS_CI_CONFIG': config}, clear=True),
                  patch.object(ci, 'product_status', return_value=''), patch.object(ci, 'git', return_value='a' * 40),
                  patch.object(ci.contract, 'load', return_value=({}, 'digest')),
                  patch.object(ci.platform, 'system', return_value='Linux'),
                  patch.object(ci.platform, 'machine', return_value='x86_64'),
                  patch.object(ci, 'candidate_pin', return_value=({'commit': 'a' * 40}, root)),
                  patch.object(ci, 'candidate_checkout') as lease,
                  patch.object(ci.shutil, 'disk_usage', return_value=SimpleNamespace(free=200 * 1024**3)) as usage,
                  patch.object(ci, 'apply_if_base') as apply):
                with self.assertRaisesRegex(ValueError, '禁止并行编译'):
                    ci.build('android', evidence)
                lease.return_value.__enter__.assert_called_once()
                usage.assert_not_called()
                apply.assert_not_called()
                lock.rmdir()
                lock.parent.rmdir()
                lock.parent.parent.rmdir()
                usage.reset_mock()
                if ci.os.name == 'posix':
                    build_out = lock.parent.parent
                    build_out.symlink_to(alias, target_is_directory=True)
                    with self.assertRaisesRegex(ValueError, 'physical directory'):
                        ci.build('android', evidence)
                    usage.assert_not_called()
                    apply.assert_not_called()
                    self.assertFalse((alias / 'args.gn').exists())
                    build_out.unlink()
                self.assertFalse((site / 'src/out/AegisAndroid/.aegis-ci/build-number.json').exists())

    @patch('android_cipd.android_build_uses_private_inputs', return_value=True)
    def test_android_checks_evidence_and_private_capacity_before_copying_or_patching(self, _):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            site, private, evidence = root / 'site', root / 'private', root / 'evidence'
            src, snapshot = site / 'src', private / 'snapshot'
            (src / 'out/AegisAndroid').mkdir(parents=True)
            site.chmod(0o755)
            private.mkdir(mode=0o700)
            (src / 'BUILD.gn').touch()
            (site / '.gclient').touch()
            ci.write_json(evidence / 'upstream/latest.json', {})
            env = {'CHROMIUM_ROOT': str(site), 'AEGIS_ANDROID_PRIVATE_BUILD_ROOT': str(private),
                   'AEGIS_CI_CONFIG': self.android_config(root, src, minFreeGiB=60)}
            guards = {'android_counter_path': lambda _: site / 'counter'}
            with (patch.dict(ci.os.environ, env, clear=True),
                  patch.object(ci, 'product_status', return_value=''), patch.object(ci, 'git', return_value='a' * 40),
                  patch.object(ci.contract, 'load', return_value=({}, 'digest')),
                  patch.object(ci.platform, 'system', return_value='Linux'),
                  patch.object(ci.platform, 'machine', return_value='x86_64'),
                  patch.object(ci, 'candidate_pin', return_value=({'commit': 'a' * 40}, root)),
                  patch.object(ci, 'candidate_checkout'), patch.object(ci, 'verify_repository_indexes'),
                  patch.object(ci.runpy, 'run_path', return_value=guards),
                  patch('android_build_snapshot.preflight_private_build') as provider,
                  patch('android_build_snapshot.admit_registered_sync') as admit,
                  patch('android_build_snapshot.create_snapshot', return_value=snapshot) as copy,
                  patch.object(ci.shutil, 'disk_usage') as usage,
                  patch.object(ci, 'apply_if_base', side_effect=RuntimeError('fixture reached private patching')) as apply):
                for low, message in ((evidence, '验收证据盘可用空间不足'), (private, 'Private Android storage lacks')):
                    with self.subTest(low=low.name):
                        usage.side_effect = lambda path: SimpleNamespace(free=(0 if path == low else 60) * 1024**3)
                        with self.assertRaisesRegex(ValueError, message):
                            ci.build('android', evidence)
                        self.assertEqual([call.args[0] for call in usage.call_args_list],
                                         [evidence] if low == evidence else [evidence, private])
                        admit.assert_not_called()
                        copy.assert_not_called()
                        apply.assert_not_called()
                        usage.reset_mock()
                usage.side_effect = lambda path: SimpleNamespace(free=(60 if path in (private, evidence) else 0) * 1024**3)
                provider.side_effect = ValueError('versioned recursive dependency verifier from #444')
                with self.assertRaisesRegex(ValueError, 'versioned recursive'):
                    ci.build('android', evidence)
                admit.assert_not_called()
                copy.assert_not_called()
                apply.assert_not_called()
                provider.side_effect = None
                with patch.dict(ci.os.environ, {'AEGIS_ANDROID_PRIVATE_BUILD_ROOT': ''}):
                    with self.assertRaisesRegex(ValueError, 'AEGIS_ANDROID_PRIVATE_BUILD_ROOT'):
                        ci.build('android', evidence)
                admit.assert_not_called()
                copy.assert_not_called()
                apply.assert_not_called()
                usage.reset_mock()
                with self.assertRaisesRegex(RuntimeError, 'fixture reached private patching'):
                    ci.build('android', evidence)
                self.assertEqual([call.args[0] for call in usage.call_args_list], [evidence, private])
                self.assertEqual(copy.call_args.args, (site, private))
                self.assertEqual(copy.call_args.kwargs['minimum_free_gib'], 60)
                self.assertEqual(apply.call_args.args[0], snapshot / 'src')
                self.assertFalse((src / 'out/AegisAndroid/.aegis-ci').exists())

    @patch('android_cipd.android_build_uses_private_inputs', return_value=True)
    def test_android_build_keeps_instrumentation_profile_through_verification(self, _):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            site, private, evidence = root / 'site', root / 'private', root / 'evidence'
            source, job = site / 'src', private / 'candidate'
            source.mkdir(parents=True)
            site.chmod(0o755)
            (source / 'BUILD.gn').touch()
            (site / '.gclient').touch()
            counter = root / 'counter.json'
            ci.write_json(counter, {'number': 0})
            ci.write_json(evidence / 'upstream/latest.json', {})
            base, head, tree, v8_tree = (letter * 40 for letter in 'abcd')
            identity = {'chromiumBase': base, 'sourceHead': head, 'chromiumTree': tree, 'v8Tree': v8_tree}
            out = job / 'src/out/AegisAndroid'
            env = {'CHROMIUM_ROOT': str(site), 'AEGIS_ANDROID_PRIVATE_BUILD_ROOT': str(private),
                   'AEGIS_CI_CONFIG': self.android_config(root, source,
                       acceptanceCommand=[str(Path(sys.executable).resolve())])}
            guards = {'android_counter_path': lambda _: counter, 'require_sync_solutions': lambda *a, **kw: None,
                      'consume_android_number': lambda *a: None}

            def invoke(command, cwd, log, disk_path, minimum, **options):
                if log.name in ('gn.log', 'build.log'):
                    self.assertEqual(options['site_fd'], 8)
                if log.name == 'build.log':
                    self.assertEqual(command[-2:], ['chrome_public_apk', 'aegis_agent_core_unittests'])
                    (out / 'apks').mkdir()
                    (out / 'apks/ChromePublic.apk').write_bytes(b'synthetic APK')
                if log.name == 'acceptance.log':
                    log.write_text('synthetic acceptance')
                    baseline = json.loads((evidence / 'feature-baseline.json').read_bytes())
                    ci.write_json(evidence / 'acceptance.json', {
                        **baseline, 'runId': 'local-1', 'artifactSha256': ci.sha256(evidence / 'candidate.apk'),
                        'checks': dict.fromkeys(ci.REQUIRED_CHECKS, 'passed'), 'evidenceFiles': [log.name]})

            def git(repo, *args):
                if args[0] == 'status':
                    return ''
                if args[-1] == 'HEAD^{tree}':
                    return v8_tree if repo.name == 'v8' else tree
                return head

            with (patch.dict(ci.os.environ, env, clear=True),
                  patch.object(ci, 'product_status', return_value=''), patch.object(ci, 'git', side_effect=git),
                  patch.object(ci.contract, 'load', return_value=({'features': []}, 'digest')),
                  patch.object(ci.contract, 'validate_version', return_value=('1.0.0.1', 1)),
                  patch.object(ci.contract, 'validate_features'),
                  patch.object(ci.platform, 'system', return_value='Linux'),
                  patch.object(ci.platform, 'machine', return_value='x86_64'),
                  patch.object(ci, 'candidate_pin', return_value=({'commit': base}, root)),
                  patch.object(ci, 'candidate_checkout') as checkout, patch.object(ci, 'verify_repository_indexes'),
                  patch.object(ci, 'apply_if_base'), patch.object(ci, 'verify_tree', side_effect=[tree, v8_tree]),
                  patch.object(ci.runpy, 'run_path', return_value=guards), patch.object(ci, 'run', side_effect=invoke) as run,
                  patch.object(ci.shutil, 'disk_usage', return_value=SimpleNamespace(free=200 * 1024**3)),
                  patch.multiple('android_build_snapshot', preflight_private_build=DEFAULT, admit_registered_sync=DEFAULT,
                                 private_job_directory=DEFAULT, require_external_snapshot=DEFAULT,
                                 require_free_space=DEFAULT, create_snapshot=DEFAULT, verify_private_inputs=DEFAULT,
                                 seal_private_inputs=DEFAULT, verify_snapshot_source=DEFAULT,
                                 check_snapshot_lease=DEFAULT, revalidate_private_inputs=DEFAULT) as snapshot):
                checkout.return_value.__enter__.return_value = 8
                snapshot['private_job_directory'].return_value = private
                snapshot['create_snapshot'].return_value = job
                snapshot['verify_snapshot_source'].return_value = identity
                snapshot['verify_private_inputs'].side_effect = (
                    lambda job, site, verified, profile: {**verified, 'profile': profile})
                ci.build('android', evidence)

            self.assertEqual([invocation.args[0][0] for invocation in run.call_args_list[:2]],
                             [job / 'src/buildtools/linux64/gn', job / 'src/third_party/ninja/ninja'])
            self.assertEqual(snapshot['create_snapshot'].call_args.kwargs['profile'], 'internal')
            snapshot['verify_private_inputs'].assert_called_once_with(job, site, identity, 'internal')
            inputs = {**identity, 'profile': 'internal'}
            snapshot['seal_private_inputs'].assert_called_once_with(job, inputs)
            snapshot['check_snapshot_lease'].assert_called_once_with(
                job, job / 'src', 8, require_inputs=True, profile='internal')
            self.assertEqual(snapshot['revalidate_private_inputs'].call_args_list, [call(job, inputs, descriptor=8)] * 2)
            result = json.loads((evidence / 'result.json').read_bytes())
            self.assertEqual(result['androidInputs'], inputs)
            self.assertEqual(result['status'], 'candidate_validated')

    def test_running_command_monitors_output_and_log_devices_once_each(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            log = base / 'build.log'
            device = base.stat().st_dev
            for separate in (False, True):
                with self.subTest(separate=separate):
                    disk = SimpleNamespace(stat=lambda: SimpleNamespace(st_dev=device + int(separate)))
                    visited = []

                    def free(path):
                        visited.append(path)
                        return SimpleNamespace(free=2 * 1024**3 if path is disk else 0)

                    with (patch.object(ci.shutil, 'disk_usage', side_effect=free),
                          patch.object(ci.subprocess, 'Popen') as spawn,
                          patch.object(ci.time, 'sleep'),
                          patch.object(ci, 'stop_candidate_process') as stop):
                        child = spawn.return_value
                        child.poll.side_effect = [None, 0]
                        child.returncode = 0
                        if separate:
                            with self.assertRaisesRegex(RuntimeError, '空间不足'):
                                ci.run([sys.executable], base, log, disk, 1)
                            child.wait.assert_called()
                        else:
                            ci.run([sys.executable], base, log, disk, 1)
                        self.assertNotIn('env', spawn.call_args.kwargs)
                        self.assertNotIn('pass_fds', spawn.call_args.kwargs)
                        self.assertIs(visited[0], disk)
                        self.assertEqual(len(visited), 2 if separate else 1)
                        if separate:
                            stop.assert_called_once_with(child)
                            if ci.os.name == 'nt':
                                self.assertEqual(visited[1], log.parent)
                            else:
                                self.assertIsInstance(visited[1], int)

    def test_log_rotation_preserves_monitoring_and_monitor_failure_reaps_build(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            log = base / 'build.log'
            disk = SimpleNamespace(stat=lambda: SimpleNamespace(st_dev=base.stat().st_dev + 1))
            for fail in (False, True):
                with self.subTest(fail=fail):
                    visited = []

                    def available(volume):
                        if volume is disk:
                            if ci.os.name != 'nt':
                                log.rename(base / 'old.log')
                            return SimpleNamespace(free=2 * 1024**3)
                        visited.append(volume)
                        if fail:
                            raise OSError('evidence filesystem unavailable')
                        # The open log or its containing directory survives rotation.
                        ci.os.stat(volume)
                        return SimpleNamespace(free=2 * 1024**3)

                    with (patch.object(ci.shutil, 'disk_usage', side_effect=available),
                          patch.object(ci.subprocess, 'Popen') as spawn,
                          patch.object(ci, 'stop_candidate_process') as stop,
                          patch.object(ci.time, 'sleep')):
                        child = spawn.return_value
                        child.poll.side_effect = [None, 0]
                        child.returncode = 0
                        if fail:
                            with self.assertRaisesRegex(OSError, 'filesystem unavailable'):
                                ci.run([sys.executable], base, log, disk, 1)
                            stop.assert_called_once_with(child)
                            child.wait.assert_called_once()
                        else:
                            ci.run([sys.executable], base, log, disk, 1)
                            stop.assert_not_called()
                        self.assertEqual(len(visited), 1)
                    if ci.os.name != 'nt':
                        (base / 'old.log').unlink()

    @unittest.skipUnless(ci.os.name == 'posix', 'POSIX process group cleanup')
    def test_monitor_error_reaps_the_running_child(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            child_pid = root / 'child.pid'
            worker = ('import os,sys,time; from pathlib import Path; '
                      'Path(sys.argv[1]).write_text(str(os.getpid())); time.sleep(5)')

            def unavailable(_path):
                deadline = time.monotonic() + 3
                while not child_pid.is_file() and time.monotonic() < deadline:
                    time.sleep(.01)
                self.assertTrue(child_pid.is_file())
                raise OSError('disk monitor unavailable')

            with (patch.object(ci.shutil, 'disk_usage', side_effect=unavailable),
                  self.assertRaisesRegex(OSError, 'disk monitor unavailable')):
                ci.run([sys.executable, '-c', worker, child_pid], root, root / 'build.log', root, 1)
            with self.assertRaises(ChildProcessError):
                ci.os.waitpid(int(child_pid.read_text()), ci.os.WNOHANG)

    def test_desktop_stages_monitor_the_volume_they_write(self):
        for name, upstream in (('mac', False), ('mac', True), ('windows', False)):
            with self.subTest(platform=name, upstream=upstream), tempfile.TemporaryDirectory() as directory:
                site = Path(directory).resolve()
                src, evidence = site / 'src', site / 'evidence'
                out = src / 'out' / ci.PLATFORMS[name][4]
                out.mkdir(parents=True)
                (src / 'BUILD.gn').touch()
                (site / '.gclient').touch()
                report = evidence / ('mac/latest.json' if upstream else 'upstream/latest.json')
                ci.write_json(report, {})
                (out / 'mini_installer.exe').write_bytes(b'fixture')
                monitored = {}

                def invoke(command, cwd, log, disk_path, minimum, **_):
                    monitored[log.name] = disk_path
                    if log.name == 'package.log':
                        Path(command[-1]).write_bytes(b'fixture')

                def disk_usage(path):
                    return SimpleNamespace(free=(120 if path in (out, evidence) else 0) * 1024**3)

                def git(_repo, *args):
                    return 'b' * 40 if args[-1].endswith(':v8') else 'c' * 40

                with (patch.dict(ci.os.environ, {}, clear=True), patch.object(ci, 'product_status', return_value=''),
                      patch.object(ci, 'read_build_config', return_value={'sourceRoot': str(src)}),
                      patch.object(ci, 'git', side_effect=git), patch.object(ci, 'apply_if_base'),
                      patch.object(ci, 'verify_tree', return_value='d' * 40),
                      patch.object(ci.contract, 'load', return_value=({'features': []}, 'digest')),
                      patch.object(ci, 'candidate_pin', return_value=({'commit': 'a' * 40}, site)),
                      patch.object(ci.platform, 'system', return_value=ci.PLATFORMS[name][1]),
                      patch.object(ci.platform, 'machine', return_value=sorted(ci.PLATFORMS[name][2])[0]),
                      patch.object(ci.contract, 'validate_version', return_value=('1.0.0.1', 1)),
                      patch.object(ci, 'mac_product_version', return_value=('1.0.0.1', 1)),
                      patch.object(ci.shutil, 'disk_usage', side_effect=disk_usage),
                      patch.object(ci, 'run', side_effect=invoke),
                      self.assertRaisesRegex(ValueError, '未配置真实运行验收命令')):
                    ci.build(name, evidence, mac_upstream=upstream)
                for target in ('aegis_agent_core_unittests', 'aegis_github_update_unittests'):
                    self.assertEqual(monitored[target + '.log'], out)
                if name == 'mac':
                    self.assertEqual(monitored['candidate-sign-0.log' if upstream else 'gcsa-sign.log'], out)
                    self.assertEqual(monitored['package.log'], evidence)

    def test_candidate_workflow_routes_to_supported_host_architectures(self):
        workflow = (ci.ROOT / '.github/workflows/chromium-candidate.yml').read_text()
        routes = dict(re.findall(r"- platform: (\w+)\s+labels: '([^']+)'", workflow))
        self.assertEqual(set(routes), set(ci.PLATFORMS))
        label_architectures = {'X64': {'amd64', 'x86_64'},
                               'ARM64': {'arm64', 'aarch64'}}
        for platform, route in routes.items():
            labels = json.loads(route)
            with self.subTest(platform=platform):
                self.assertIn('self-hosted', labels)
                self.assertTrue(any(architectures & ci.PLATFORMS[platform][2]
                                    for label, architectures in label_architectures.items()
                                    if label in labels), labels)

    def test_workflow_output_is_not_mistaken_for_dirty_source(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            def git(*args):
                return ci.git(root, *args)
            git('init', '-q'); git('config', 'user.name', 'test')
            git('config', 'user.email', 'test@example.invalid')
            (root / 'source.txt').write_text('产品输入')
            git('add', 'source.txt'); git('commit', '-qm', '初始输入')
            (root / 'ci-evidence').mkdir()
            (root / 'ci-evidence/result.json').write_text('{}')
            self.assertEqual(ci.product_status(root), '')
            (root / 'new-feature.txt').write_text('新增功能')
            self.assertIn('new-feature.txt', ci.product_status(root))
            git('add', 'ci-evidence/result.json')
            with self.assertRaisesRegex(ValueError, '已跟踪'):
                ci.product_status(root)

    def test_receipt_rejects_other_artifact_or_run(self):
        value = {'artifactSha256': 'aaa', 'runId': '1',
                 'checks': dict.fromkeys(ci.REQUIRED_CHECKS, 'passed'), 'evidenceFiles': ['ui.log']}
        ci.validate_receipt(value, 'aaa', '1')
        for artifact, run in [('bbb', '1'), ('aaa', '2')]:
            with self.assertRaises(ValueError):
                ci.validate_receipt(value, artifact, run)

    def test_receipt_rejects_missing_runtime_or_cve_checks(self):
        for key in ci.REQUIRED_CHECKS:
            value = {'artifactSha256': 'aaa', 'runId': '1',
                     'checks': dict.fromkeys(ci.REQUIRED_CHECKS, 'passed'), 'evidenceFiles': ['ui.log']}
            value['checks'][key] = 'skipped'
            with self.assertRaises(ValueError):
                ci.validate_receipt(value, 'aaa', '1')

    def test_android_gn_contract_handles_comments_without_ignoring_duplicates(self):
        checker = Path(__file__).resolve().parents[4] / 'scripts/ci/check-android-platform-inputs.py'
        verify = runpy.run_path(str(checker))['verify_gn_settings']
        expected = {'target_cpu': 'arm64'}
        verify('target_cpu = "arm64" # Android ABI', expected)
        with self.assertRaisesRegex(ValueError, 'target_cpu'):
            verify('target_cpu = "arm64"\ntarget_cpu = "x64" # duplicate', expected)

    def test_required_android_pin_cannot_fall_back(self):
        with tempfile.TemporaryDirectory() as directory:
            browser = Path(directory)
            (browser / 'CHROMIUM_VERSION').write_text('158.0.8127.37', encoding='ascii')
            (browser / 'CHROMIUM_COMMIT').write_text('a' * 40, encoding='ascii')
            with self.assertRaisesRegex(ValueError, '缺少独立平台 pin'):
                ci.read_candidate_pin('android', browser, require_override=True)
            self.assertEqual(ci.read_candidate_pin('windows', browser)[0]['version'], '158.0.8127.37')

    def test_platform_pin_does_not_borrow_desktop_version(self):
        with tempfile.TemporaryDirectory() as directory:
            browser = Path(directory)
            (browser / 'CHROMIUM_VERSION').write_text('153.0.8010.37')
            (browser / 'CHROMIUM_COMMIT').write_text('a' * 40)
            report = {'status': 'checked', 'errors': [], 'candidates': {
                'Mac': {'version': '153.0.8010.37', 'commit': 'a' * 40},
                'Android': {'version': '153.0.8010.36', 'commit': 'b' * 40}}}
            ci.candidate_pin('mac', report, browser)
            with self.assertRaises(ValueError):
                ci.candidate_pin('android', report, browser)
            (browser / 'ci-pins').mkdir()
            (browser / 'ci-pins/android.json').write_text(json.dumps({
                'version': '153.0.8010.36', 'commit': 'b' * 40, 'patchDirectory': 'patches/android'}))
            self.assertEqual(ci.candidate_pin('android', report, browser)[0]['commit'], 'b' * 40)
            report['errors'] = ['network failed']
            with self.assertRaises(ValueError):
                ci.candidate_pin('mac', report, browser)

    def test_acceptance_command_requires_absolute_executable(self):
        with tempfile.TemporaryDirectory() as directory:
            executable = Path(directory) / 'acceptance'
            executable.write_text('#!/bin/sh\nexit 0\n')
            executable.chmod(0o755)
            self.assertEqual(ci.command_argv([str(executable), '--fixture'], allow_path_lookup=False),
                             [str(executable.resolve()), '--fixture'])
            with self.assertRaisesRegex(ValueError, '绝对可执行文件路径'):
                ci.command_argv(['python3', 'acceptance.py'], allow_path_lookup=False)

    def test_system_tool_resolution_is_absolute(self):
        resolved = Path(ci.system_tool('git'))
        self.assertTrue(resolved.is_absolute())
        self.assertTrue(resolved.is_file())

    def test_git_keeps_literal_arguments_and_isolated_environment_without_shell(self):
        # argv 和隔离环境原样传入；命令中的元字符不能被包装成 shell 文本。
        executable = ci.git_executable()
        environment = {'GIT_NO_LAZY_FETCH': '1'}
        with patch.object(ci.subprocess, 'check_output', return_value='value\n') as output:
            self.assertEqual(ci.git('repo & data', 'rev-parse', 'HEAD^{tree}', env=environment, timeout=30), 'value')
        output.assert_called_once_with(
            [executable, '-C', 'repo & data', 'rev-parse', 'HEAD^{tree}'],
            env=environment, text=True, shell=False, timeout=30)

    @unittest.skipUnless(ci.os.name == 'nt', 'Windows 原生 Git 入口契约')
    def test_windows_git_rejects_resolved_batch_entry(self):
        # 即使名为 git.exe 的入口解析到了批处理，也必须拒绝进入命令解释器。
        with patch.object(ci, 'system_tool', return_value='C:/tools/git.cmd'):
            with self.assertRaisesRegex(ValueError, '原生 EXE'):
                ci.git_executable()

    @unittest.skipUnless(ci.os.name == 'nt', 'Windows 原生 Git 入口契约')
    def test_windows_git_preserves_tree_expression_with_batch_shadowing(self):
        # depot_tools 可将 git.bat 放在 PATH 前端；对象表达式必须按原样交给原生 Git。
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, wrapper = root / 'source & literal', root / 'wrapper'
            wrapper.mkdir()
            (wrapper / 'git.bat').write_text('@echo off\nexit /b 87\n', encoding='ascii')
            native_git = ci.system_tool('git.exe')
            # 以下三个进程只建立本测试的临时仓库；原生绝对入口与固定子命令均不经 shell。
            # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit.dangerous-subprocess-use-audit
            subprocess.run([native_git, 'init', '-q', str(source)], check=True, shell=False)  # nosec B603
            # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit.dangerous-subprocess-use-audit
            subprocess.run([native_git, '-C', str(source), '-c', 'user.name=CI test',  # nosec B603
                            '-c', 'user.email=ci@example.invalid', 'commit',
                            '--allow-empty', '-qm', 'base'], check=True, shell=False)
            # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit.dangerous-subprocess-use-audit
            expected = subprocess.check_output(  # nosec B603
                [native_git, '-C', str(source), 'rev-parse', 'HEAD^{tree}'], text=True, shell=False).strip()
            with patch.dict(ci.os.environ, {'PATH': str(wrapper) + ci.os.pathsep + ci.os.environ['PATH']}):
                self.assertEqual(Path(ci.system_tool('git')).suffix.lower(), '.bat')
                self.assertEqual(ci.git(source, 'rev-parse', 'HEAD^{tree}'), expected)
                literal = 'literal & caret ^ value'
                ci.git(source, 'config', 'fixture.literal', literal)
                self.assertEqual(ci.git(source, 'config', '--get', 'fixture.literal'), literal)

    def test_windows_system_tool_uses_system_root(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(
                ci.os.environ, {'SystemRoot': directory}, clear=False):
            system32 = Path(directory) / 'System32'
            system32.mkdir()
            taskkill = system32 / 'taskkill.exe'
            taskkill.write_text('fixture')
            self.assertEqual(ci.windows_system_executable('taskkill.exe'),
                             str(taskkill.resolve()))

    def test_sync_replays_the_outgoing_product_revision_before_accepting_an_incoming_series(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            product, source = root / 'product', root / 'site/src'
            browser = product / 'apps/browser'
            patches = browser / 'patches-android'
            v8 = source / 'v8'
            deps = source / 'DEPS'
            committed_deps = b"gperf = 'infra/3pp/tools/gperf/${{platform}}'\n"
            v8.mkdir(parents=True)
            (patches / 'v8').mkdir(parents=True)
            (browser / 'ci-pins').mkdir()
            pin_path = browser / 'ci-pins/android.json'

            def format_patch(repo):
                return subprocess.check_output(
                    [ci.git_executable(), '-C', str(repo), 'format-patch', '-1', '--stdout'])

            for repo in (product, source, v8):
                ci.git(repo, 'init', '-q')
                ci.git(repo, 'config', 'user.name', 'Fixture')
                ci.git(repo, 'config', 'user.email', 'test@example.invalid')
                ci.git(repo, 'config', 'core.autocrlf', 'false')
                ci.git(repo, 'config', 'commit.gpgsign', 'false')
            (v8 / 'input').write_bytes(b'base\n')
            ci.git(v8, 'add', 'input')
            ci.git(v8, 'commit', '-qm', 'V8 base')
            link = ci.git(v8, 'rev-parse', 'HEAD')
            ci.git(source, 'update-index', '--add', '--cacheinfo', f'160000,{link},v8')
            (source / 'input').write_bytes(b'base\n')
            deps.write_bytes(committed_deps)
            ci.git(source, 'add', 'DEPS', 'input')
            ci.git(source, 'commit', '-qm', 'Chromium base')
            base = ci.git(source, 'rev-parse', 'HEAD')
            ci.write_json(pin_path, {'version': '158.0.8127.92', 'commit': base, 'patchDirectory': patches.name})
            for repo, folder in ((v8, patches / 'v8'), (source, patches)):
                (repo / 'input').write_bytes(b'replayed\n')
                ci.git(repo, 'commit', '-qm', 'outgoing patch', '--', 'input')
                (folder / 'fixture.patch').write_bytes(format_patch(repo))
                (folder / 'series').write_text('fixture.patch\n')
            ci.git(product, 'add', '.')
            ci.git(product, 'commit', '-qm', 'accepted product inputs')
            ci.git(v8, 'commit', '--amend', '-qm', 'alternate replay identity')
            outgoing_v8 = ci.git(v8, 'rev-parse', 'HEAD')
            outgoing_chromium = ci.git(source, 'rev-parse', 'HEAD')
            ci.git(v8, 'checkout', '-q', '--detach', link)
            (v8 / 'input').write_bytes(b'updated\n')
            ci.git(v8, 'commit', '-qam', 'replacement incoming patch')
            replacement = format_patch(v8)
            (v8 / 'input').write_bytes(b'extra\n')
            ci.git(v8, 'commit', '-qam', 'additional incoming patch')
            extra = format_patch(v8)
            ci.git(v8, 'checkout', '-q', '--detach', outgoing_v8)
            (source / '.git/shallow').write_bytes((base + '\n').encode())
            guard = runpy.run_path(str(ci.BROWSER / 'scripts/ci/android_cipd.py'))
            with (patch.object(ci, 'ROOT', product), patch.object(ci, 'BROWSER', browser),
                  patch.object(ci.runpy, 'run_path', return_value=guard)):
                incoming = 'f' * 40
                ci.git(source, 'update-index', '--skip-worktree', 'DEPS')
                deps.write_bytes(b"gperf = 'infra/3pp/tools/gperf/linux-amd64'\n")
                self.assertEqual(ci.git(source, 'ls-files', '-v', '--', 'DEPS'), 'S DEPS')
                with patch.object(ci, 'sys', SimpleNamespace(platform='linux')):
                    self.check_sync_replay_trust(root, source, v8, patches, incoming, guard)
                    deps.write_bytes(committed_deps + b'# unrelated change\n')
                    with self.assertRaisesRegex(ValueError, 'local Chromium changes'):
                        ci.verify_sync_v8(source, patches, incoming)
                deps.write_bytes(committed_deps)
                ci.git(source, 'update-index', '--no-skip-worktree', 'DEPS')
                (patches / 'v8/fixture.patch').write_bytes(replacement)
                ci.git(product, 'commit', '-qam', 'replace V8 patch with the same Chromium pin')
                ci.verify_sync_v8(source, patches, base)
                (patches / 'v8/extra.patch').write_bytes(extra)
                (patches / 'v8/series').write_text('fixture.patch\nextra.patch\n')
                ci.write_json(pin_path, {'version': '158.0.8127.99', 'commit': incoming, 'patchDirectory': patches.name})
                ci.git(product, 'add', '.')
                ci.git(product, 'commit', '-qm', 'add an incoming V8 patch')
                ci.verify_sync_v8(source, patches, incoming)
                self.assertEqual(ci.git(source, 'rev-parse', 'HEAD'), outgoing_chromium)
                self.assertEqual(ci.git(v8, 'rev-parse', 'HEAD'), outgoing_v8)
                product_boundary = product / '.git/shallow'
                product_boundary.write_bytes((ci.git(product, 'rev-parse', 'HEAD') + '\n').encode())
                with self.assertRaisesRegex(ValueError, 'authenticated outgoing patch series'):
                    ci.verify_sync_v8(source, patches, incoming)
                product_boundary.unlink()

                (v8 / 'input').write_bytes(b'changed\n')
                with self.assertRaisesRegex(ValueError, 'local V8 changes'):
                    ci.verify_sync_v8(source, patches, incoming)
                ci.git(v8, 'commit', '--amend', '-qam', 'unrelated local V8 contents at the same depth')
                with self.assertRaisesRegex(ValueError, 'authenticated outgoing patch series'):
                    ci.verify_sync_v8(source, patches, incoming)
                ci.git(v8, 'reset', '--hard', outgoing_v8)
                ci.git(v8, 'update-index', '--assume-unchanged', 'input')
                with self.assertRaisesRegex(ValueError, 'local V8 changes'):
                    ci.verify_sync_v8(source, patches, incoming)
                ci.git(v8, 'update-index', '--no-assume-unchanged', 'input')

                (source / 'input').write_bytes(b'unrelated chromium change\n')
                with self.assertRaisesRegex(ValueError, 'local Chromium changes'):
                    ci.verify_sync_v8(source, patches, incoming)
                ci.git(source, 'commit', '--amend', '-qm', 'different Chromium tree', '--', 'input')
                ci.git(source, 'tag', '158.0.8127.92', base)
                with self.assertRaisesRegex(ValueError, 'authenticated outgoing patch series'):
                    ci.verify_sync_v8(source, patches, incoming)

    def check_sync_replay_trust(self, root, source, v8, patches, incoming, guard):
        xdg = root / 'xdg'
        config = xdg / 'git/config'
        config.parent.mkdir(parents=True)
        ambient = {key: value for key, value in ci.os.environ.items() if not key.startswith('GIT_')}
        ambient.update(XDG_CONFIG_HOME=str(xdg), GIT_CONFIG_NOSYSTEM='1', GIT_DIR=str(root / 'absent'))
        actual_git = subprocess.check_output
        executable = ci.git_executable()
        broad = ['*', source.parent.as_posix() + '/*', 'src', 'src/v8']
        cases = (('exact grants', [source.as_posix(), v8.as_posix(), *broad], [(v8, True), (source, True)]),
                 ('Chromium grant reset', [source.as_posix(), '', v8.as_posix(), *broad],
                  [(v8, True), (source, False)]),
                 ('no exact V8 grant', [source.as_posix(), *broad], [(v8, False)]))
        for label, grants, repos in cases:
            with self.subTest(trust=label):
                config.write_text('[safe]\n' + ''.join(f'\tdirectory = {json.dumps(value)}\n' for value in grants))
                trust = dict(repos)
                replayed = set()
                source_query = Mock(wraps=guard['source_query'])

                def foreign_git(command, *, env, **options):
                    self.assertEqual(command[0], executable)
                    repo = Path(command[2])
                    replayed.add(repo)
                    expected = ['-c', 'safe.directory=']
                    if trust[repo]:
                        expected += ['-c', f'safe.directory={repo.as_posix()}']
                    self.assertEqual(command[3:3 + len(expected)], expected)
                    self.assertNotEqual(command[3 + len(expected)], '-c')
                    self.assertEqual(env['GIT_CONFIG_GLOBAL'], ci.os.devnull)
                    self.assertEqual(env['GIT_CONFIG_NOSYSTEM'], '1')
                    self.assertEqual(env['GIT_ALLOW_PROTOCOL'], '')
                    self.assertEqual(env['GIT_NO_LAZY_FETCH'], '1')
                    self.assertNotIn('GIT_DIR', env)
                    # Only the fixture process simulates another UID, without changing filesystem ownership.
                    return actual_git(command, env={**env, 'GIT_TEST_ASSUME_DIFFERENT_OWNER': '1'},
                                      stderr=subprocess.PIPE, **options)

                with (patch.dict(ci.os.environ, ambient, clear=True),
                      patch.dict(guard, {'source_query': source_query}),
                      patch.object(ci.subprocess, 'check_output', side_effect=foreign_git)):
                    if all(trust.values()):
                        ci.verify_sync_v8(source, patches, incoming)
                    else:
                        with self.assertRaisesRegex(ValueError, 'authenticated outgoing patch series'):
                            ci.verify_sync_v8(source, patches, incoming)
                self.assertEqual(source_query.call_args_list,
                                 [call(repo, executable) for repo in (source, v8, ci.ROOT)])
                self.assertEqual(replayed, set(trust))

    def test_real_git_replay_detects_wrong_tree_and_preserves_worktree(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            src, patches = root / 'src', root / 'patches'
            src.mkdir(); patches.mkdir()
            def git(*args):
                return subprocess.check_output(['git', '-C', str(src), *args], text=True).strip()
            git('init', '-q'); git('config', 'user.name', 'CI test'); git('config', 'user.email', 'ci@example.invalid')
            git('config', 'core.autocrlf', 'false')
            (src / 'code.txt').write_text('base\n', newline='\n')
            git('add', 'code.txt'); git('commit', '-qm', 'base')
            base = git('rev-parse', 'HEAD')
            (src / 'code.txt').write_text('fixed\n', newline='\n')
            git('commit', '-qam', 'fix')
            # 补丁是 Git 输出的字节流，不能经平台换行转换后再重放。
            (patches / 'fix.patch').write_bytes(subprocess.check_output(
                ['git', '-C', str(src), 'format-patch', '-1', '--stdout']))
            (patches / 'series').write_text('fix.patch\n')
            fresh = root / 'fresh'
            # 克隆首次检出就必须固定 LF；之后再关闭 autocrlf 会把已检出的 CRLF 视为脏文件。
            # 模拟宿主启用自动换行，验证夹具不借用用户的 Git 配置才能通过。
            with patch.dict(ci.os.environ, {'GIT_CONFIG_COUNT': '1',
                    'GIT_CONFIG_KEY_0': 'core.autocrlf', 'GIT_CONFIG_VALUE_0': 'true'}):
                # 克隆源与目的地均为本测试创建的临时目录；使用已解析的原生 Git，禁用 shell。
                # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit.dangerous-subprocess-use-audit, python.lang.security.audit.dangerous-subprocess-use-tainted-env-args.dangerous-subprocess-use-tainted-env-args
                subprocess.run([ci.git_executable(), '-c', 'core.autocrlf=false', 'clone', '-q',  # nosec B603
                                str(src), str(fresh)], check=True, shell=False)
            subprocess.run(['git', '-C', str(fresh), 'config', 'core.autocrlf', 'false'], check=True)
            subprocess.run(['git', '-C', str(fresh), 'checkout', '-q', '--detach', base], check=True)
            ci.apply_if_base(fresh, base, patches, root / 'apply.log')
            ci.verify_tree(fresh, base, patches)
            self.assertEqual((fresh / 'code.txt').read_text(), 'fixed\n')
            before = git('rev-parse', 'HEAD')
            ci.verify_tree(src, base, patches)
            self.assertEqual(git('rev-parse', 'HEAD'), before)
            self.assertEqual((src / 'code.txt').read_text(), 'fixed\n')
            (src / 'code.txt').write_text('unrelated\n')
            with self.assertRaises(ValueError):
                ci.verify_tree(src, base, patches)
            git('commit', '-qam', 'unrelated')
            with self.assertRaises(ValueError):
                ci.verify_tree(src, base, patches)
            self.assertEqual((src / 'code.txt').read_text(), 'unrelated\n')

    def test_replay_keeps_intermediate_objects_out_of_shared_repository(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            src, patches = root / 'source with spaces', root / 'patches'
            src.mkdir(); patches.mkdir()
            def git(*args):
                return ci.git(src, *args)
            git('init', '-q'); git('config', 'user.name', 'CI test')
            git('config', 'user.email', 'ci@example.invalid')
            git('config', 'core.autocrlf', 'false')
            (src / 'value').write_text('base\n', newline='\n')
            git('add', 'value'); git('commit', '-qm', '基线')
            base = git('rev-parse', 'HEAD')
            for name in ('intermediate', 'final'):
                (src / 'value').write_text(name + '\n', newline='\n')
                git('commit', '-qam', name)
                (patches / (name + '.patch')).write_bytes(subprocess.check_output(
                    [ci.system_tool('git'), '-C', str(src), 'format-patch', '-1', '--stdout']))
            (patches / 'series').write_text('intermediate.patch\nfinal.patch\n')
            linked = root / 'linked worktree'
            git('worktree', 'add', '-q', '--detach', str(linked), 'HEAD')
            objects = src / '.git/objects'
            intermediate = git('rev-parse', 'HEAD^:value')
            missing_object = objects / intermediate[:2] / intermediate[2:]
            # 最终树与基线仍完整，只有重放过程需要的中间对象不存在。
            # Windows 的 Git 松散对象带只读属性；仅解除本测试创建的目标对象再模拟缺失。
            missing_object.chmod(0o600)
            missing_object.unlink()
            before = {p.relative_to(objects): p.read_bytes() for p in objects.rglob('*') if p.is_file()}
            expected_tree = git('rev-parse', 'HEAD^{tree}')
            real_git = ci.git

            def offline_git(source, *args, env=None):
                # 缺失对象不能让校验阶段自动联网；临时共享路径必须使用 LF，兼容 Windows Git。
                self.assertIsNotNone(env)
                self.assertEqual(env.get('GIT_NO_LAZY_FETCH'), '1')
                if 'GIT_OBJECT_DIRECTORY' in env:
                    alternate = Path(env['GIT_OBJECT_DIRECTORY']) / 'info/alternates'
                    self.assertEqual(alternate.read_bytes(), (objects.resolve().as_posix() + '\n').encode())
                return real_git(source, *args, env=env)

            for checkout in (src, linked):
                with self.subTest(checkout=checkout.name):
                    with patch.dict(ci.os.environ, {'GIT_NO_LAZY_FETCH': '0'}), patch.object(ci, 'git', offline_git):
                        self.assertEqual(ci.verify_tree(checkout, base, patches), expected_tree)
                    self.assertFalse(missing_object.exists())
                    self.assertEqual(
                        {p.relative_to(objects): p.read_bytes() for p in objects.rglob('*') if p.is_file()}, before)

    def test_series_rejects_traversal(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            (path / 'series').write_text('../external.patch\n')
            with self.assertRaises(ValueError):
                ci.series(path)

    def test_missing_machine_config_emits_failed_evidence(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(ci.os.environ, {}, clear=True):
            evidence = Path(directory)
            with self.assertRaisesRegex(ValueError, 'AEGIS_CI_CONFIG'):
                ci.build('windows', evidence)
            result = json.loads((evidence / 'result.json').read_text())
            self.assertEqual(result['status'], 'failed')
            self.assertFalse(result['releaseReady'])
            self.assertEqual(result['runtimeAcceptance'], 'pending')

    def test_summary_keeps_missing_installation_explicit(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(ci.os.environ, {}, clear=True):
            path = Path(directory)
            ci.write_json(path / 'result.json', {'platform': 'android', 'status': 'failed', 'runtimeAcceptance': 'pending', 'error': 'device missing'})
            ci.summary(path)
            self.assertIn('device missing', (path / 'summary.md').read_text())
            self.assertIn('未执行', (path / 'summary.md').read_text())

    def test_upstream_monitor_avoids_stale_branch_and_evidence_cache_growth(self):
        workflow = (ci.ROOT / '.github/workflows/chromium-upstream.yml').read_text()
        self.assertIn('branches: [main]', workflow)
        self.assertNotIn('codex/ci/chromium-three-platform', workflow)
        self.assertIn('group: chromium-upstream-monitor\n  cancel-in-progress: false', workflow)
        self.assertIn("github.event_name != 'schedule' || github.repository == 'gcsagroup/aegis-browser'", workflow)
        self.assertIn('ci-evidence/upstream/latest.json', workflow)
        self.assertIn('ci-evidence/upstream/last-success.json', workflow)
        self.assertIn('ci-evidence/upstream/state.json', workflow)
        self.assertNotIn('path: ci-evidence/upstream\n', workflow)
        self.assertIn('chromium-upstream-state-', workflow)
        self.assertIn('chromium-upstream-', workflow)
        self.assertIn('rm -rf ci-evidence/upstream/runs ci-evidence/upstream/sources', workflow)

    def test_patch_conflict_is_preserved_for_manual_review(self):
        source = inspect.getsource(ci.apply_if_base)
        self.assertIn("raise RuntimeError('补丁冲突已保留：' + name)", source)
        self.assertNotIn("'am', '--abort'", source)

    def test_android_site_config_supports_windows_hosts_without_geteuid(self):
        import android_cipd
        real_os = ci.os
        windows_os = SimpleNamespace(**{**{key: value for key, value in real_os.__dict__.items() if key != 'geteuid'},
                                        'name': 'nt'})
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            site = root / 'site'
            (site / 'src').mkdir(parents=True)
            config = Path(self.android_config(root, site / 'src'))
            config.chmod(0o666)
            with (patch.object(android_cipd, 'os', windows_os),
                  patch.object(ci, 'os', windows_os)):
                parsed, identity = android_cipd.read_android_site_config(config, candidate=True, include_config=True)
                self.assertEqual(parsed['sourceRoot'], str(site / 'src'))
                self.assertEqual(len(identity), 2)
                lock = site / '.aegis-ci-lock'
                with ci.candidate_checkout(lock, True):
                    self.assertTrue(lock.is_dir())
                self.assertFalse(lock.exists())
                alias = root / 'config-hardlink.json'
                real_os.link(config, alias)
                with self.assertRaisesRegex(ValueError, 'protected root- or builder-owned file'):
                    android_cipd.read_android_site_config(config, candidate=True)

    def test_candidate_workflow_is_manual_until_dedicated_runners_are_ready(self):
        workflow = (ci.ROOT / '.github/workflows/chromium-candidate.yml').read_text()
        trigger = workflow.split('permissions:', 1)[0]
        self.assertIn('workflow_dispatch:', trigger)
        self.assertNotIn('\n  push:', trigger)


if __name__ == '__main__':
    unittest.main()
