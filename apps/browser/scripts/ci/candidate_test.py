"""验证版本、补丁、平台隔离和产物验收约束。"""
from contextlib import ExitStack
from functools import partial
import hashlib
import importlib.util
import inspect
import io
import json
import os
import re
import shlex
import shutil
import stat
from pathlib import Path
from types import SimpleNamespace
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
import runpy
import signal
import socket
import tarfile
import threading
import zipfile
from unittest.mock import ANY, DEFAULT, Mock, call, patch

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
    def setUp(self):
        environment = patch.dict(os.environ)
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop("CHROMIUM_ROOT", None)

    @unittest.skipUnless(ci.os.name == 'posix', 'POSIX checkout cancellation')
    def test_candidate_sigterm_during_verification_releases_only_its_own_lock(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            lock = root / '.aegis-ci-lock'
            previous = signal.getsignal(signal.SIGTERM)
            with self.assertRaises(InterruptedError):
                with ci.candidate_checkout(lock, False):
                    os.kill(os.getpid(), signal.SIGTERM)
            self.assertFalse(lock.exists())
            self.assertEqual(signal.getsignal(signal.SIGTERM), previous)
            lock.mkdir()
            with self.assertRaises(FileExistsError):
                with ci.candidate_checkout(lock, False):
                    self.fail('entered another operation’s lock')
            self.assertTrue(lock.is_dir())

    @unittest.skipUnless(sys.platform == 'linux', 'Linux candidate subprocess supervisor')
    def test_candidate_interrupt_waits_for_the_command_before_unlock(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'worker.py').write_text("""
import signal, time
from pathlib import Path
def stop(*args):
    Path('stopping').touch()
    while not Path('release').exists():
        time.sleep(0.01)
    raise SystemExit(143)
signal.signal(signal.SIGTERM, stop)
Path('started').touch()
while not Path('release').exists():
    time.sleep(0.01)
""")
            driver = """
import candidate, sys
from pathlib import Path
root = Path.cwd()
lock = root / '.aegis-ci-lock'
lock.mkdir()
try:
    candidate.run([sys.executable, 'worker.py'], root, root / 'log', root, 0)
finally:
    lock.rmdir()
"""
            env = dict(os.environ, PYTHONPATH=str(Path(__file__).parent.resolve()))
            with subprocess.Popen([sys.executable, '-c', driver], cwd=root, env=env,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE) as launcher:
                try:
                    for name in ('started', 'stopping'):
                        deadline = time.monotonic() + 10
                        while not (root / name).exists() and time.monotonic() < deadline and launcher.poll() is None:
                            time.sleep(0.02)
                        self.assertTrue((root / name).is_file(), name)
                        self.assertTrue((root / '.aegis-ci-lock').is_dir())
                        if name == 'started':
                            launcher.send_signal(signal.SIGINT)
                finally:
                    (root / 'release').touch()
                    launcher.communicate(timeout=20)
                self.assertNotEqual(launcher.returncode, 0)
                self.assertFalse((root / '.aegis-ci-lock').exists())

    @unittest.skipUnless(hasattr(signal, 'SIGHUP'), 'POSIX supervisor signals')
    def test_candidate_interrupt_during_supervisor_cleanup(self):
        previous = signal.getsignal(signal.SIGTERM)
        with patch.object(ci.subprocess, 'Popen') as spawn:
            process = spawn.return_value
            def finish():
                signal.raise_signal(signal.SIGTERM)
                return 0
            process.poll.side_effect = finish
            with self.assertRaises(InterruptedError):
                with ci.supervised_linux_command(['fixture'], None, None, None, ''):
                    pass
        self.assertEqual(signal.getsignal(signal.SIGTERM), previous)

    def test_profile_stdout_is_separate_from_runner_diagnostics(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            arguments = root / 'args.gn'
            log = root / 'stderr.log'
            ci.run([sys.executable, '-c', 'import sys; print("args"); print("warning", file=sys.stderr)'],
                   root, log, root, 0, stdout_path=arguments)
            self.assertEqual(arguments.read_text(), 'args\n')
            self.assertEqual(log.read_text(), 'warning\n')

    @unittest.skipIf(ci.os.name == 'nt', '测试需要创建符号链接')
    def test_profile_stdout_and_log_replace_existing_links_without_writing_targets(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sentinel = root / 'sentinel'
            sentinel.write_text('preserve')
            arguments, log = root / 'args.gn', root / 'stderr.log'
            for path in (arguments, log):
                path.symlink_to(sentinel)
            ci.run([sys.executable, '-c', 'import sys; print("args"); print("warning", file=sys.stderr)'],
                   root, log, root, 0, stdout_path=arguments)
            self.assertEqual(sentinel.read_text(), 'preserve')
            self.assertFalse(arguments.is_symlink())
            self.assertFalse(log.is_symlink())
            self.assertEqual(arguments.read_text(), 'args\n')
            self.assertEqual(log.read_text(), 'warning\n')

    @unittest.skipIf(ci.os.name == 'nt', '测试需要创建符号链接')
    def test_candidate_counter_ignores_old_fixed_temporary_path(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            counter = root / 'build-number.json'
            sentinel = root / 'sentinel'
            sentinel.write_text('preserve')
            old_temp = counter.with_suffix('.json.tmp')
            old_temp.symlink_to(sentinel)
            ci.write_json(counter, {'number': 2})
            self.assertEqual(json.loads(counter.read_text(encoding='utf-8')), {'number': 2})
            self.assertFalse(counter.is_symlink())
            self.assertTrue(old_temp.is_symlink())
            self.assertEqual(sentinel.read_text(encoding='utf-8'), 'preserve')
            with patch.dict(ci.os.__dict__):
                ci.os.__dict__.pop('fchmod', None)
                self.assertFalse(hasattr(ci.os, 'fchmod'))
                ci.write_json(counter, {'number': 3})
            self.assertEqual(json.loads(counter.read_text(encoding='utf-8')), {'number': 3})

    def test_android_candidate_preserves_one_previous_build_for_operator_retirement(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            tracking = output / '.aegis-ci'
            tracking.mkdir()
            intermediate = output / 'obj' / 'browser.dex'
            intermediate.parent.mkdir()
            intermediate.write_bytes(b'previous')
            archive = ci.archive_android_candidate_outputs(output, tracking)
            self.assertEqual((archive / 'obj/browser.dex').read_bytes(), b'previous')
            intermediate.parent.mkdir()
            intermediate.write_bytes(b'current')
            with self.assertRaisesRegex(ValueError, re.escape(str(archive))):
                ci.archive_android_candidate_outputs(output, tracking)
            self.assertEqual(intermediate.read_bytes(), b'current')
            self.assertEqual((archive / 'obj/browser.dex').read_bytes(), b'previous')

    def android_config(self, root, source, **options):
        path = root / 'runner.json'
        ci.write_json(path, {'sourceRoot': str(source), 'androidAdb': None, **options})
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
            change_artifact = False

            def git(repo, *args):
                if args[0] == 'status':
                    return ''
                if args[0] == 'rev-parse' and args[-1] == 'HEAD^{tree}':
                    return v8_tree if repo.name == 'v8' else chromium_tree
                return commit

            def run(command, cwd, log, *_args, **_options):
                self.assertEqual(cwd, src)
                if log.name in ('gn.log', 'android-access-core.log', 'build.log'):
                    self.assertIn(out, command)
                if log.name == 'build.log':
                    self.assertEqual(command[-2:], ['chrome_public_apk', 'aegis_agent_core_unittests'])
                    (out / 'apks').mkdir()
                    (out / 'apks/ChromePublic.apk').write_bytes(b'candidate fixture')
                if log.name == 'acceptance.log':
                    runtime = Path(command[command.index('--evidence') + 1])
                    (runtime / 'device.log').write_text('fixture acceptance')
                    baseline = json.loads(Path(command[command.index('--baseline') + 1]).read_bytes())
                    self.assertEqual(baseline['platform'], 'android-arm64')
                    self.assertEqual(baseline['nativeTargets'], ['chrome_public_apk', 'aegis_agent_core_unittests'])
                    ci.write_json(Path(command[command.index('--receipt') + 1]), {
                        **baseline, 'runId': 'local-1', 'artifactSha256': ci.sha256(evidence / 'candidate.apk'),
                        'checks': dict.fromkeys(ci.REQUIRED_CHECKS, 'passed'),
                        'evidenceFiles': ['device.log'], 'featureChecks': {}})
                    if change_artifact:
                        (evidence / 'candidate.apk').write_bytes(b'changed during acceptance')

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
                  patch.object(ci, 'verify_tree', side_effect=[chromium_tree, v8_tree]) as replay,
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
                                 ['android-torrent.log', 'gn.log', 'android-access-core.log', 'build.log',
                                  'product-resources.log', 'acceptance.log'])
                result = json.loads((evidence / 'result.json').read_bytes())
                self.assertEqual(result['status'], 'candidate_validated')
                self.assertEqual(result['artifactSha256'], ci.sha256(evidence / 'candidate.apk'))
                raw = evidence / result['runtimeReceipt']['file']
                self.assertEqual(result['runtimeReceipt']['sha256'], ci.sha256(raw))
                accepted = json.loads((evidence / 'acceptance.json').read_bytes())
                self.assertEqual(evidence / accepted['evidenceFiles'][0], raw.parent / 'device.log')
                self.assertEqual((evidence / 'candidate.apk').read_bytes(), b'candidate fixture')
                self.assertEqual((formal / 'apks/ChromePublic.apk').read_bytes(), b'formal fixture')
                self.assertEqual((formal / 'build.ninja').read_text(), 'formal graph')
                self.assertEqual((formal / 'args.gn').read_text(), 'formal args')
                self.assertIn('use_siso = false', (out / 'args.gn').read_text())

                change_artifact = True
                number.return_value = ('1.0.0.9', 9)
                replay.side_effect = [chromium_tree, v8_tree]
                with self.assertRaisesRegex(ValueError, '候选产物在验收期间发生变化'):
                    ci.build('android', evidence)
                self.assertFalse((evidence / 'acceptance.json').exists())
                archived, = evidence.glob('acceptance-*/previous-acceptance.json')
                self.assertEqual(json.loads(archived.read_bytes()), accepted)
                self.assertEqual(json.loads((evidence / 'result.json').read_bytes())['status'], 'failed')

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

    @unittest.skipIf(ci.os.name == 'nt', 'Android candidate build uses POSIX Bash profile helper')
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
                if log.name in ('android-torrent.log', 'gn.log', 'android-access-core.log', 'build.log',
                                'product-resources.log'):
                    self.assertEqual(options['site_fd'], 8)
                if log.name == 'build.log':
                    self.assertEqual(command[-2:], ['chrome_public_apk', 'aegis_agent_core_unittests'])
                    (out / 'apks').mkdir()
                    (out / 'apks/ChromePublic.apk').write_bytes(b'synthetic APK')
                if log.name == 'acceptance.log':
                    self.assertEqual(options['site_fd'], 8)
                    runtime = Path(command[command.index('--evidence') + 1])
                    (runtime / 'device.log').write_text('synthetic acceptance')
                    baseline = json.loads(Path(command[command.index('--baseline') + 1]).read_bytes())
                    self.assertEqual(baseline['platform'], 'android-arm64')
                    self.assertEqual(baseline['nativeTargets'], ['chrome_public_apk', 'aegis_agent_core_unittests'])
                    ci.write_json(Path(command[command.index('--receipt') + 1]), {
                        **baseline, 'runId': 'local-1', 'artifactSha256': ci.sha256(evidence / 'candidate.apk'),
                        'checks': dict.fromkeys(ci.REQUIRED_CHECKS, 'passed'),
                        'evidenceFiles': ['device.log'], 'featureChecks': {}})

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

            self.assertEqual([invocation.args[0][0] for invocation in run.call_args_list[:5]],
                             ['/bin/bash', job / 'src/buildtools/linux64/gn', '/bin/bash',
                              job / 'src/third_party/ninja/ninja', sys.executable])
            self.assertEqual(run.call_args_list[0].args[0][1], ci.BROWSER / 'scripts/build-android-torrent.sh')
            self.assertEqual(run.call_args_list[2].args[0][1], evidence / 'build-android-access-core.sh')
            self.assertEqual(run.call_args_list[2].args[0][-3:], ['--product', ci.ROOT, head])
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
            platforms = (ci.sys.platform,) if ci.os.name == 'nt' else tuple(dict.fromkeys((ci.sys.platform, 'linux')))
            for platform_name in platforms:
                for separate in (False, True):
                    with self.subTest(platform=platform_name, separate=separate):
                        disk = SimpleNamespace(stat=lambda: SimpleNamespace(st_dev=device + int(separate)))
                        visited = []

                        def free(path):
                            visited.append(path)
                            return SimpleNamespace(free=2 * 1024**3 if path is disk else 0)

                        with (patch.object(ci.sys, 'platform', platform_name),
                              patch.object(ci, '_git_blob', return_value=b''),
                              patch.object(ci.shutil, 'disk_usage', side_effect=free),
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
            platforms = (ci.sys.platform,) if ci.os.name == 'nt' else tuple(dict.fromkeys((ci.sys.platform, 'linux')))
            for platform_name in platforms:
                for fail in (False, True):
                    with self.subTest(platform=platform_name, fail=fail):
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

                        with (patch.object(ci.sys, 'platform', platform_name),
                              patch.object(ci, '_git_blob', return_value=b''),
                              patch.object(ci.shutil, 'disk_usage', side_effect=available),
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
        # 在隔离环境变量前读取真实清单，避免 Windows 清空 PATH 后找不到 Git。
        contract = ci.contract.load(ci.BROWSER)
        gesture = next(f for f in contract[0]['features'] if f['id'] == 'MouseGestures')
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
                header = src / ci.contract.sparkle.PRODUCT_HEADER
                header.parent.mkdir(parents=True)
                header.write_text('fixture\n', encoding='utf-8')
                app_info = out / 'Aegis Browser.app/Contents/Info.plist'
                app_info.parent.mkdir(parents=True)
                app_info.write_bytes(ci.plistlib.dumps({}))
                config = {'sourceRoot': str(src)}
                if name == 'mac':
                    inputs = site / 'private-inputs'
                    inputs.mkdir()
                    for filename in ci.MAC_ACCESS_FILES:
                        (inputs / filename).write_text('{}', encoding='utf-8')
                    config['macAccessTestDir'] = str(inputs)
                monitored = {}

                def invoke(command, cwd, log, disk_path, minimum, **_):
                    monitored[log.name] = disk_path
                    for argument in command:
                        if str(argument).startswith('--test-launcher-summary-output='):
                            Path(str(argument).split('=', 1)[1]).write_text('{}', encoding='utf-8')
                    if log.name == 'build.log':
                        self.assertTrue(set(gesture['nativeTargets']).issubset(command))
                    if log.name == 'package.log':
                        Path(command[-1]).write_bytes(b'fixture')

                def disk_usage(path):
                    return SimpleNamespace(free=(120 if path in (out, evidence) else 0) * 1024**3)

                def git(_repo, *args):
                    return 'b' * 40 if args[-1].endswith(':v8') else 'c' * 40

                with (patch.dict(ci.os.environ, {'AEGIS_CI_CONFIG': 'fixture'}, clear=True), patch.object(ci, 'product_status', return_value=''),
                      patch.object(ci, 'read_build_config', return_value=config),
                      patch.object(ci, 'git', side_effect=git), patch.object(ci, 'apply_if_base'),
                      patch.object(ci, 'verify_tree', return_value='d' * 40),
                      patch.object(ci.contract, 'load', return_value=contract),
                      patch.object(ci, 'candidate_pin', return_value=({'commit': 'a' * 40}, site)),
                      ExitStack() as desktop_checks,
                      patch.object(ci.shutil, 'disk_usage', side_effect=disk_usage),
                      patch.object(ci, 'run', side_effect=invoke),
                      patch.object(ci, 'run_gesture_tests', return_value={'executed': 1}) as gestures,
                      self.assertRaisesRegex(ValueError, '未配置真实运行验收命令')):
                    # 单个 with 的上下文数量受 Python 静态嵌套上限约束。
                    for check in (patch.object(ci.platform, 'system', return_value=ci.PLATFORMS[name][1]),
                                  patch.object(ci.platform, 'machine', return_value=sorted(ci.PLATFORMS[name][2])[0]),
                                  patch.object(ci.contract, 'validate_version', return_value=('1.0.0.1', 1)),
                                  patch.object(ci, 'mac_product_version', return_value=('1.0.0.1', 1)),
                                  patch.object(ci.contract.sparkle, 'read_product', return_value=('1.0.0.1', None)),
                                  patch.object(ci.contract.sparkle, 'verify_product'),
                                  patch.object(ci, 'check_mac_install_history', return_value=1),
                                  patch.object(ci, 'torrent_cases', return_value=['fixture'])):
                        desktop_checks.enter_context(check)
                    suites = desktop_checks.enter_context(
                        patch.object(ci, 'run_filtered_tests', return_value={'executed': 1}))
                    ci.build(name, evidence, mac_upstream=upstream)
                gestures.assert_called_once_with(gesture, name, src, out, evidence, 100)
                self.assertEqual(suites.call_count, 6)
                result = json.loads((evidence / 'result.json').read_bytes())
                self.assertEqual(result['gestureTests'], {'executed': 1})
                self.assertEqual(result['torrentCases'], ['fixture'])
                for target in ('aegis_agent_core_unittests', 'aegis_github_update_unittests', 'aegis_torrent_unittests'):
                    self.assertEqual(monitored[target + '.log'], out)
                if name == 'mac':
                    self.assertEqual(monitored['access-gn.log'], src)
                    self.assertEqual(monitored['access-build.log'], src)
                    self.assertEqual(monitored['candidate-sign-0.log' if upstream else 'gcsa-sign.log'], out)
                    self.assertEqual(monitored['package.log'], evidence)
                else:
                    self.assertEqual(monitored['assistant-package.log'], out)

    def test_torrent_needs_safety_and_transfer_without_retries(self):
        safety = 'AegisTorrentSafetyTest.RejectsSymlinkEntry'
        transfer = 'AegisTorrentTransferTest.DownloadsIdenticalPayloadFromTwoLocalSeeds'

        def summary(*cases):
            return {'all_tests': list(cases), 'per_iteration_data': [
                {case: [{'status': 'SUCCESS'}] for case in cases}]}

        self.assertEqual(ci.torrent_cases(summary(safety, transfer)), [safety, transfer])
        for invalid in [summary(), summary(safety), summary(transfer)]:
            with self.assertRaises(ValueError):
                ci.torrent_cases(invalid)
        for attempts in [[], [{'status': 'SKIPPED'}], [{'status': 'FAILURE'}, {'status': 'SUCCESS'}]]:
            invalid = summary(safety, transfer)
            invalid['per_iteration_data'][0][transfer] = attempts
            with self.assertRaises(ValueError):
                ci.torrent_cases(invalid)

    def test_windows_number_only_cache_still_rejects_reuse_with_mac_serial(self):
        header = ('inline constexpr char kProductVersion[] = "9.2.0.378";\n'
                  'inline constexpr char kProductVersionLabel[] = "Ver 9.2.0 (378)";\n'
                  'inline constexpr unsigned kMacInstallSerial = 379;\n')
        version, number, _ = ci.contract.read_version(header)
        floor = ci.build_version_floor('windows', {'number': 378})
        with self.assertRaisesRegex(ValueError, '递增'):
            ci.contract.require_forward(version, number, floor)
        ci.contract.require_forward('9.2.0.379', 379, floor)
        ci.contract.require_forward('9.2.1.1', 1, ci.build_version_floor('windows', {'number': 378, 'version': version}))

    def test_mac_install_history_handles_legacy_cache_and_existing_app(self):
        cached = {'version': '9.2.0.378', 'number': 378}
        app = {'AegisProductVersion': '9.2.0.378', 'CFBundleShortVersionString': '0.8.0',
               'CFBundleVersion': '9000.3.78'}
        self.assertEqual(ci.check_mac_install_history(('9.2.1.1', 379), cached, app), 379)
        self.assertEqual(ci.check_mac_install_history(('9.2.1.1', 379), {'number': 378}, {}), 379)
        for bad in (None, 377, 378):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, '安装序号'):
                ci.check_mac_install_history(('9.2.1.1', bad), cached, app)
        new = {'version': '9.2.1.1', 'number': 1, 'macInstallSerial': 379}
        self.assertEqual(ci.check_mac_install_history(('9.2.1.2', 380), new, {}), 380)
        with self.assertRaisesRegex(ValueError, '安装序号'):
            ci.check_mac_install_history(('9.2.1.2', 379), new, {})
        with self.assertRaisesRegex(ValueError, '安装序号'):
            ci.check_mac_install_history(('9.2.1.2', 380), cached, dict(app, CFBundleVersion='9000.0.1'))

    def test_native_targets_follow_platform_and_deduplicate_shared_binaries(self):
        features = ci.contract.load(ci.BROWSER)[0]['features']
        mac, win, android = (ci.build_targets(name, features) for name in ('mac', 'windows', 'android'))
        for desktop in (mac, win):
            self.assertIn('aegis_gesture_unittests', desktop)
            self.assertEqual(desktop.count('aegis_browser_unittests'), 1)
            self.assertEqual(desktop.count('aegis_torrent_unittests'), 1)
            self.assertEqual(desktop.count('interactive_ui_tests'), 1)
        self.assertNotIn('aegis_gesture_unittests', android)
        self.assertNotIn('aegis_browser_unittests', android)
        self.assertNotIn('aegis_torrent_unittests', android)
        self.assertIn('aegis_uninstall_view_unittests', win)
        self.assertNotIn('aegis_uninstall_view_unittests', mac)
        self.assertIn('access_internal_test_core_mac_unittests', mac)
        self.assertNotIn('access_internal_test_core_mac_unittests', win)
        future = [{'id': 'next', 'platforms': ['android-arm64'], 'nativeTargets': ['new_unittests']}]
        self.assertIn('new_unittests', ci.build_targets('android', future))

    def test_workspace_requires_all_listed_colors_on_both_desktops(self):
        rows = {f['id']: f for f in ci.contract.load(ci.BROWSER)[0]['features']}
        feature = rows['kAegisAgentBrowserTools']
        self.assertEqual(set(feature['testFiltersByPlatform']), {'mac-arm64', 'win-x64'})
        self.assertIn('tests/enhancements/android-interface.test.mjs', rows['kAegisAgent']['regressionScripts'])
        self.assertIn('tests/enhancements/android-assistant-layout.test.mjs', rows['kAegisAgent']['regressionScripts'])
        self.assertIn('scripts/assistant-questions_test.mjs', rows['kAegisAgent']['regressionScripts'])
        prefix = 'AllGroupColors/AegisWorkspaceHandlerTest.WorkspaceRoundTripUsesSharedTabInterface/'
        cases = [prefix + '0', prefix + '1']
        results = {case: [{'status': 'SUCCESS'}] for case in cases}

        def emit(argv, cwd, log, source, minimum):
            self.assertEqual(Path(argv[0]).stem, 'aegis_browser_unittests')
            self.assertIn('--gtest_filter=' + prefix + '*', argv)
            self.assertIn('--test-launcher-retry-limit=0', argv)
            path = next(a.split('=', 1)[1] for a in argv if str(a).startswith('--test-launcher-summary-output='))
            Path(path).write_text(json.dumps({'all_tests': cases, 'per_iteration_data': [results]}))

        with tempfile.TemporaryDirectory() as tmp, patch.object(ci, 'run', side_effect=emit):
            root = Path(tmp)
            for name in ('mac', 'windows'):
                report = ci.run_workspace_tests(feature, name, root, root, root, 0)
                self.assertEqual(report['cases'], cases)
            results.pop(cases[1])
            with self.assertRaisesRegex(ValueError, '不完整'):
                ci.run_workspace_tests(feature, 'windows', root, root, root, 0)
            cases.clear()
            results.clear()
            with self.assertRaisesRegex(ValueError, '清单为空'):
                ci.run_workspace_tests(feature, 'mac', root, root, root, 0)

    def test_link_requires_history_and_both_account_cases(self):
        feature = next(f for f in ci.contract.load(ci.BROWSER)[0]['features'] if f['id'] == 'aegis-link-desktop-sync')
        cases = {
            'components_unittests': ['HistoryQueryResult.RangeCompletionRequiresExplicitFinalPage'],
            'aegis_browser_unittests': ['AegisUIHandlerTest.LinkStorageBelongsToTheNativeAccountView',
                                        'AegisUIHandlerTest.SettingsSignInRequiresAnActionAndKeepsTheDetailPage'],
        }
        self.assertEqual(set(feature['nativeTargets']), set(cases))
        for tests in cases.values():
            self.assertTrue(set(tests) <= set(feature['testFilters']))

        def emit(argv, cwd, log, source, minimum):
            tests = cases[Path(argv[0]).stem]
            path = Path(next(a.split('=', 1)[1] for a in argv if str(a).startswith('--test-launcher-summary-output=')))
            path.write_text(json.dumps({'all_tests': tests, 'per_iteration_data': [
                {case: [{'status': 'SUCCESS'}] for case in tests}]}), encoding='utf-8')

        with tempfile.TemporaryDirectory() as directory, patch.object(ci, 'run', side_effect=emit):
            root = Path(directory)
            def verify(platform):
                return ci.run_filtered_tests(feature, platform, root, root, root, 0, prefix='link-', suite='账号同步')

            self.assertEqual(verify('windows')['executed'], 3)
            cases['aegis_browser_unittests'].pop()
            with self.assertRaisesRegex(ValueError, '未命中'):
                verify('mac')
            cases['components_unittests'].clear()
            with self.assertRaisesRegex(ValueError, '清单为空'):
                verify('windows')

    def test_desktop_assistant_requires_conversation_and_capture(self):
        feature = next(f for f in ci.contract.load(ci.BROWSER)[0]['features']
                       if f['id'] == 'desktop-assistant-workpage')
        self.assertEqual(set(feature['platforms']), {'mac-arm64', 'win-x64'})
        self.assertEqual(feature['nativeTargets'], ['unit_tests'])
        cases = ['AssistantConversationTest.Session', 'AssistantCaptureTest.Navigation']

        def emit(argv, cwd, log, source, minimum):
            self.assertIn('--test-launcher-retry-limit=0', argv)
            path = next(arg.split('=', 1)[1] for arg in argv if str(arg).startswith('--test-launcher-summary-output='))
            Path(path).write_text(json.dumps({'all_tests': cases, 'per_iteration_data': [
                {case: [{'status': 'SUCCESS'}] for case in cases}]}), encoding='utf-8')

        with tempfile.TemporaryDirectory() as directory, patch.object(ci, 'run', side_effect=emit):
            root = Path(directory)
            for platform in ('mac', 'windows'):
                report = ci.run_filtered_tests(feature, platform, root, root, root, 0, prefix='assistant-', suite='助手工作页')
                self.assertEqual(report['cases'], sorted(cases))
            cases.pop()
            with self.assertRaisesRegex(ValueError, '未命中'):
                ci.run_filtered_tests(feature, 'mac', root, root, root, 0, prefix='assistant-', suite='助手工作页')

    def test_gesture_summary_requires_all_selected_cases_once(self):
        case = 'AegisGestureSettingsTest.Practice'
        for attempts in ([], [{'status': 'SKIPPED'}], [{'status': 'FAILURE'}, {'status': 'SUCCESS'}]):
            with self.subTest(attempts=attempts), self.assertRaises(ValueError):
                ci.gesture_cases({'all_tests': [case], 'per_iteration_data': [{case: attempts}]}, ['*'])
        with self.assertRaisesRegex(ValueError, '执行不完整'):
            ci.gesture_cases({'all_tests': [case], 'per_iteration_data': [{}]}, ['*'])

    def test_chromium_setup_skip_is_not_a_pass(self):
        case = 'AccessSiteProxyProductTest.OnOffOnUsesRealCoreAndCommittedRevision'
        attempt = {'status': 'SUCCESS'}
        summary = {'all_tests': [case], 'per_iteration_data': [{case: [attempt]}]}
        for parts in ([{'type': 'success'}, {'type': 'skip'}], [{'type': 'fatal_failure'}],
                      [None], [{}], None, {}):
            attempt['result_parts'] = parts
            with self.subTest(parts=parts), self.assertRaises(ValueError):
                ci.checked_cases(summary, ['AccessSiteProxyProductTest.*'], '站点代理')
        attempt['result_parts'] = [{'type': 'success'}]
        self.assertEqual(ci.checked_cases(summary, ['*'], '站点代理'), {case})
        for tag in ('EARLY_SUMMARY', 'CAUGHT_TERMINATION_SIGNAL', 'BROKEN_TEST_EARLY_EXIT'):
            with self.subTest(tag=tag), self.assertRaises(ValueError):
                ci.checked_cases(dict(summary, global_tags=[tag]), ['*'], '站点代理')

    def test_mac_inputs_required_outside_build_and_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            src, evidence = root / 'src', root / 'evidence'
            inputs = root / 'test inputs'
            for directory in (src, evidence, inputs):
                directory.mkdir()
            for value in (None, 'relative', str(src), str(evidence), str(inputs)):
                with self.subTest(value=value), self.assertRaises(ValueError):
                    ci.mac_access_inputs({'macAccessTestDir': value}, src, evidence)
            for directory in (src, evidence, inputs):
                for filename in ('core-manifest.json', 'node.json'):
                    (directory / filename).write_text('{}')
            for directory in (src, evidence):
                with self.assertRaises(ValueError):
                    ci.mac_access_inputs({'macAccessTestDir': str(directory)}, src, evidence)
            config = {'macAccessTestDir': str(inputs)}
            self.assertEqual(ci.mac_access_inputs(config, src, evidence), inputs)
            dev = src / ci.MAC_ACCESS_OUT
            for upload in (src, src / 'out', src / 'OUT', dev, dev / 'nested'):
                with self.subTest(upload=upload), self.assertRaises(ValueError):
                    ci.mac_access_inputs(config, src, upload)
            (inputs / 'node.json').write_text('')
            with self.assertRaises(ValueError):
                ci.mac_access_inputs(config, src, evidence)

    def test_mac_coordinator_rejects_input_changes_during_execution(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            src, inputs = root / 'src', root / 'inputs'
            dev = src / ci.MAC_ACCESS_OUT
            dev.mkdir(parents=True)
            inputs.mkdir()
            (dev / 'args.gn').write_text('dev')
            (dev / ci.MAC_COORDINATOR).write_bytes(b'test')
            public = root / 'summary.json'
            case = 'AccessSiteProxyProductTest.Enable'

            def change(argv, cwd, log, source, minimum):
                (inputs / filename).write_text('changed')
                raw = Path(argv[-1].split('=', 1)[1])
                raw.write_text(json.dumps({'all_tests': [case], 'per_iteration_data': [
                    {case: [{'status': 'SUCCESS', 'result_parts': []}]}]}))

            for filename in ('node.json', 'core-manifest.json'):
                for name in ('core-manifest.json', 'node.json'):
                    (inputs / name).write_text('initial')
                with self.subTest(filename=filename), patch.object(ci, 'run', side_effect=change):
                    with self.assertRaisesRegex(ValueError, '输入发生变化'):
                        ci.run_mac_coordinator(src, inputs, [], public, [case], '代理', 0)
                    self.assertFalse(public.exists())
                    self.assertFalse(list(dev.rglob(filename)))

    def test_mac_coordinator_build_uses_separate_dev_output(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(ci, 'run') as run:
            root = Path(tmp).resolve()
            src = root / 'src'
            release = src / 'out/AegisRelease'
            release.mkdir(parents=True)
            official = (ci.BROWSER / 'args/aegis-release.gn').read_bytes()
            (release / 'args.gn').write_bytes(official)
            ci.build_mac_coordinator(src, 'gn', 'ninja', 3, root, 30)
            gen, build = (call.args[0] for call in run.call_args_list)
            dev = src / 'out/AegisCandidateAccessTests'
            self.assertEqual(gen[:3], ['gn', 'gen', dev])
            self.assertIn('--check', gen)
            args = next(arg for arg in gen if str(arg).startswith('--args='))
            self.assertIn('is_official_build = false', args)
            self.assertIn('aegis_access_product_channel = "debug"', args)
            self.assertNotIn('node.json', args)
            self.assertEqual(build, ['ninja', '-C', dev, '-j', '3', 'access_service_coordinator_unittests'])
            self.assertEqual((release / 'args.gn').read_bytes(), official)
            (dev / '.aegis').mkdir(parents=True)
            (dev / '.aegis/build.lock').touch()
            with self.assertRaises(ValueError):
                ci.build_mac_coordinator(src, 'gn', 'ninja', 3, root, 30)
            self.assertEqual(run.call_count, 2)

    def test_mac_transport_and_site_proxy_targets_are_platform_specific(self):
        features = ci.contract.load(ci.BROWSER)[0]['features']
        dedicated = {'p01_transport_unittests', 'access_site_proxy_session_unittests',
                     'access_site_proxy_bubble_unittests'}
        mac = ci.build_targets('mac', features)
        self.assertTrue(dedicated <= set(mac))
        self.assertEqual(mac.count('access_service_coordinator_unittests'), 1)
        for platform in ('windows', 'android'):
            self.assertTrue(dedicated.isdisjoint(ci.build_targets(platform, features)))

    def test_translation_and_platform_entries_require_each_native_suite(self):
        features = ci.contract.load(ci.BROWSER)[0]['features']
        by_id = {row['id']: row for row in features}
        mobile = by_id['android-page-translation']
        self.assertEqual(mobile['platforms'], ['android-arm64'])
        self.assertIn('tests/enhancements/android-interface.test.mjs', mobile['regressionScripts'])
        self.assertIn('tests/enhancements/android-page-translation.test.mjs', mobile['regressionScripts'])
        self.assertIn('scripts/reading-workspace_test.mjs', by_id['desktop-page-translation']['regressionScripts'])
        self.assertNotIn('browser_tests', ci.build_targets('android', features))
        browser = ['AegisReadingTranslationTest.ParsesOnlyCompleteBatches',
                   'AegisReadingTranslationTest.OnlyTheIntendedPanelMayConsumePageActions',
                   'ReadingPanelDisabledBrowserTest.KeepsNativeTranslation',
                   'AegisAgentBrowserTest.ReadingPageTranslationRequiresConfiguredModel',
                   'AegisAgentBrowserTest.ReadingPageTranslationStaysInDocument']
        for test in ('ReadingTranslationOpensForSourceTab', 'PageContextMenuOffersOneTranslationEntry',
                     'InternalPageHasNoPageTranslationCommand'):
            browser.extend(f'ActionsAndLegacy/WebpageCaptureCommandBrowserTest.{test}/{i}' for i in (0, 1))
        for test in browser:
            self.assertIn(test, by_id['desktop-page-translation']['testFilters'])
        setup = ['AegisInstallUiTest.Show', 'AegisOverallProgressTest.Step', 'AegisInstallProgressTest.Step',
                 'AegisLaunchPolicyTest.Start', 'MiniInstallerConfigurationTest.HasInvalidSwitch',
                 'MiniInstallerTest.WorkDirTemp', 'SetupUnpackArchiveTest.Unpack',
                 'MiniInstallerConfigurationTest.AegisInteractiveInstall']
        cases = {'browser_tests': browser, 'setup_unittests': setup,
                 'p01_transport_unittests': ['CoreTlsTest.InvalidSocketCannotStartHandshake'],
                 'access_service_coordinator_unittests': ['AccessSiteProxyProductTest.Enable',
                                                         'AccessRetryNavigationProductTest.Retry'],
                 'access_site_proxy_session_unittests': ['AccessSiteProxySessionTest.Disable'],
                 'access_site_proxy_bubble_unittests': ['AccessSiteProxyBubbleModelTest.Show'],
                 'installer_util_unittests': ['LzmaUtilTest.OpenArchiveTest', 'WorkItemListTest.ExecutionSuccess']}

        def emit(argv, cwd, log, source, minimum):
            self.assertIn('--test-launcher-jobs=1', argv)
            self.assertIn('--test-launcher-retry-limit=0', argv)
            self.assertIn('--test-launcher-test-part-results-limit=-1', argv)
            tests = cases[Path(argv[0]).stem]
            path = Path(next(arg.split('=', 1)[1] for arg in argv if str(arg).startswith('--test-launcher-summary-output=')))
            private = Path(argv[0]).stem == ci.MAC_COORDINATOR
            inputs_args = [arg for arg in argv if str(arg).startswith('--aegis-access-dev-')]
            if private:
                self.assertEqual(argv[0], dev / ci.MAC_COORDINATOR)
                snapshot = Path(inputs_args[0].split('=', 1)[1]).parent
                self.assertTrue(snapshot.is_relative_to(log.parent))
                self.assertEqual(inputs_args, ['--aegis-access-dev-core-manifest=' + str(snapshot / 'core-manifest.json'),
                                               '--aegis-access-dev-node-config=' + str(snapshot / 'node.json')])
                for filename in ('core-manifest.json', 'node.json'):
                    self.assertEqual((snapshot / filename).read_bytes(), (inputs / filename).read_bytes())
                self.assertTrue(log.is_relative_to(dev) and path.is_relative_to(dev))
            else:
                self.assertEqual(argv[0].parent, release)
                self.assertEqual(inputs_args, [])
            attempt = {'status': 'SUCCESS'}
            if private:
                attempt.update(output_snippet='local-only', result_parts=[{'type': verdict, 'message': 'local-only'}])
            path.write_text(json.dumps({'all_tests': tests, 'per_iteration_data': [
                {test: [attempt] for test in tests}]}), encoding='utf-8')

        with tempfile.TemporaryDirectory() as tmp, patch.object(ci, 'run', side_effect=emit):
            root = Path(tmp).resolve()
            src, inputs = root / 'src', root / 'test inputs'
            release = src / 'out/AegisRelease'
            dev = src / ci.MAC_ACCESS_OUT
            dev.mkdir(parents=True)
            (dev / 'args.gn').write_text('is_official_build = false')
            (dev / ci.MAC_COORDINATOR).write_bytes(b'test-only')
            evidence = root / 'evidence'
            evidence.mkdir()

            inputs.mkdir()
            for filename in ('core-manifest.json', 'node.json'):
                (inputs / filename).write_text('local-only')

            def run_mac():
                return ci.run_desktop_entry_tests(features, 'mac', src, release, evidence, 0, mac_inputs=inputs)

            with self.assertRaisesRegex(ValueError, '禁止回退'):
                ci.run_desktop_entry_tests(features, 'mac', src, release, evidence, 0)
            verdict = 'skip'
            with self.assertRaisesRegex(ValueError, '跳过'):
                run_mac()
            verdict = 'success'
            report = run_mac()
            receipt = report['mac-access-site-proxy-session']['summaries'][ci.MAC_COORDINATOR]
            path = evidence / receipt['file']
            self.assertEqual(receipt['sha256'], ci.sha256(path))
            self.assertEqual(json.loads(path.read_text())['binarySha256'], ci.sha256(dev / ci.MAC_COORDINATOR))
            self.assertNotIn('local-only', path.read_text())
            binding = json.loads(path.read_text())['privateReceiptSha256']
            self.assertIn(binding, [ci.sha256(p) for p in dev.glob('receipt-*/inputs.json')])
            self.assertFalse(list(dev.rglob('node.json')))
            self.assertEqual(set(report), {'desktop-page-translation', 'p01-two-hop-tls',
                                           'mac-access-site-proxy-session'})
            self.assertEqual(report['desktop-page-translation']['cases'], sorted(browser))
            self.assertEqual(report['p01-two-hop-tls']['executed'], 1)
            self.assertEqual(report['mac-access-site-proxy-session']['executed'], 4)
            # 会话和弹窗都有结果，也不能漏掉失败后的重试导航。
            coordinator = cases['access_service_coordinator_unittests']
            retry = coordinator.pop()
            with self.assertRaisesRegex(ValueError, '未命中'):
                run_mac()
            coordinator.append(retry)
            # 缺少一种菜单模式时，其余用例通过也不够。
            missing = browser.pop()
            with self.assertRaisesRegex(ValueError, '未命中'):
                run_mac()
            browser.extend([missing, 'AegisBrowserOnlyEntryTest.NoTaskPanelWithoutRuntime'])
            report = ci.run_desktop_entry_tests(features, 'windows', src, release, evidence, 0)
            self.assertNotIn('p01-two-hop-tls', report)
            self.assertNotIn('mac-access-site-proxy-session', report)
            self.assertEqual(report['kAegisLegacyTaskPanel']['cases'], browser[-1:])
            self.assertIn(setup[-1], report['windows-installer-progress']['cases'])
            # 另一个配置测试仍命中通配符，不能替代目录配置用例。
            setup.pop()
            with self.assertRaisesRegex(ValueError, '未命中'):
                ci.run_desktop_entry_tests(features, 'windows', src, release, evidence, 0)

    def test_gesture_invocation_needs_fresh_output_and_both_pdf_modes(self):
        feature = next(f for f in ci.contract.load(ci.BROWSER)[0]['features'] if f['id'] == 'MouseGestures')
        unit = ['AegisGestureRecognizerTest.Click', 'AegisGestureSettingsTest.Practice']
        ui = ['AegisGestureBrowserTest.Menu', 'AllPdfModes/AegisGesturePdfTest.Pages/0']
        def emit(argv, cwd, log, source, minimum):
            self.assertIn('--test-launcher-jobs=1', argv)
            self.assertIn('--test-launcher-retry-limit=0', argv)
            tests = unit if Path(argv[0]).stem == 'aegis_gesture_unittests' else ui
            path = Path(next(a.split('=', 1)[1] for a in argv if str(a).startswith('--test-launcher-summary-output=')))
            path.write_text(json.dumps({'all_tests': tests, 'per_iteration_data': [
                {case: [{'status': 'SUCCESS'}] for case in tests}]}), encoding='utf-8')
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with patch.object(ci, 'run', side_effect=emit):
                with self.assertRaisesRegex(ValueError, 'GuestView 或 OOPIF'):
                    ci.run_gesture_tests(feature, 'windows', root, root, root, 0)
                ui.append('AllPdfModes/AegisGesturePdfTest.Pages/1')
                verified = ci.run_gesture_tests(feature, 'mac', root, root, root, 0)
                self.assertEqual(verified['executed'], 5)
                for row in verified['summaries'].values():
                    self.assertEqual(row['sha256'], ci.sha256(root / row['file']))
            with patch.object(ci, 'run'), self.assertRaises(FileNotFoundError):
                ci.run_gesture_tests(feature, 'mac', root, root, root, 0)

    def test_candidate_workflow_routes_to_supported_host_architectures(self):
        workflow = (ci.ROOT / '.github/workflows/chromium-candidate.yml').read_text(encoding='utf-8')
        route_table = re.search(r"fromJSON\('(\{\s*\"mac\".*?\})'\)\[", workflow, re.S)
        routes = json.loads(route_table[1])
        native_labels = routes.pop('android-x64')
        self.assertEqual(set(routes), set(ci.PLATFORMS))
        self.assertEqual(set(routes['android']),
                         {'self-hosted', 'Linux', 'ARM64', 'aegis-upstream', 'aegis-android-linux-arm64'})
        self.assertRegex(workflow, r"android_native_x64:\n[^\n]*\n\s+type: boolean\n\s+default: false")
        self.assertEqual(set(native_labels), {'self-hosted', 'Linux', 'X64', 'aegis-upstream'})
        matrix = re.search(r"platform: \$\{\{ fromJSON\(inputs\.android_native_x64 && '(.*?)' \|\| '(.*?)'\)", workflow)
        self.assertEqual(json.loads(matrix[1]), ['android'])
        self.assertEqual(set(json.loads(matrix[2])), set(ci.PLATFORMS))
        self.assertIn("[matrix.platform == 'android' && needs.preflight.outputs.android-native-x64 == 'true' && "
                      "'android-x64' || matrix.platform]",
                      ' '.join(workflow.split()))
        self.assertIn("if: ${{ github.repository == 'gcsagroup/aegis-browser' && inputs.android_native_x64 && "
                      '(inputs.windows_hosted_trial || inputs.windows_preflight_only) }}', workflow)
        for job in ('reject-conflicting-trials', 'preflight', 'build', 'summary'):
            condition = workflow.split(f'  {job}:\n', 1)[1].split('    if: ', 1)[1].splitlines()[0]
            self.assertIn("github.repository == 'gcsagroup/aegis-browser'", condition)
        for job in ('windows-trial-preflight', 'windows-hosted-trial'):
            condition = workflow.split(f'  {job}:\n', 1)[1].split('    if: ', 1)[1].splitlines()[0]
            self.assertTrue(condition.startswith('${{ !inputs.android_native_x64 &&'), condition)
        readiness_step = workflow.split('      - name: 检查构建机接入状态\n', 1)[1].split('      - name:', 1)[0]
        self.assertIn('ANDROID_X64_READY: ${{ vars.AEGIS_ANDROID_NATIVE_X64_READY }}', readiness_step)
        self.assertIn("ANDROID_NATIVE_X64: ${{ inputs.android_native_x64 || "
                      "vars.AEGIS_ANDROID_CANDIDATE_NATIVE_X64 == 'true' }}", readiness_step)
        self.assertIn('if [ "$ANDROID_NATIVE_X64" = true ] && [ "$ANDROID_X64_READY" != true ]; then', readiness_step)
        self.assertIn('if [ "$ANDROID_ONLY" != true ] && [ "$RUNNERS_READY" != true ]; then', readiness_step)
        self.assertIn("AEGIS_ANDROID_CANDIDATE_HOST_ARCH: ${{ matrix.platform == 'android' && "
                      "(needs.preflight.outputs.android-native-x64 == 'true' && 'x86_64' || 'aarch64') || '' }}", workflow)
        build = workflow.split('  build:\n', 1)[1].split('  summary:\n', 1)[0]
        self.assertIn('ci-evidence/candidate-${{ matrix.platform }}-${{ github.run_id }}-${{ github.run_attempt }}', build)
        self.assertIn('path.mkdir(parents=True)', build)
        self.assertIn('name: ${{ needs.preflight.outputs.upstream-artifact }}', build)
        self.assertIn('path: ${{ env.CANDIDATE_EVIDENCE_DIR }}/upstream', build)
        self.assertEqual(build.count('--evidence "${{ env.CANDIDATE_EVIDENCE_DIR }}"'), 3)
        self.assertEqual(build.count("if: ${{ always() && steps.evidence.outcome == 'success' }}"), 1)
        self.assertEqual(build.count("if: ${{ always() && steps.upload_tree.outcome == 'success' }}"), 2)
        self.assertLess(build.index('candidate.py verify-upload'), build.index('candidate.py summary'))
        self.assertLess(build.index('candidate.py verify-upload'), build.index('uses: actions/upload-artifact'))
        self.assertNotIn('path: ci-evidence\n', build)
        self.assertIn("success() && steps.candidate.outcome == 'success' && steps.summary.outcome == 'success' &&", build)
        self.assertIn("steps.upload.outcome == 'success' && steps.upload.outputs.artifact-id != ''", build)
        self.assertIn("entry.name.startswith('.') or entry.is_symlink()", build)
        label_architectures = {'X64': {'amd64', 'x86_64'},
                               'ARM64': {'arm64', 'aarch64'}}
        for platform, labels in routes.items():
            with self.subTest(platform=platform):
                self.assertIn('self-hosted', labels)
                self.assertTrue(any(architectures & ci.PLATFORMS[platform][2]
                                    for label, architectures in label_architectures.items()
                                    if label in labels), labels)

    def test_candidate_upload_tree_checks_unlisted_diagnostics(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            evidence = Path('ci-evidence') / 'candidate-test'
            logs = workspace / evidence / 'logs'
            logs.mkdir(parents=True)
            record = logs / 'result'
            record.write_text('ok')
            ci.verify_candidate_upload_tree(workspace, evidence)
            if ci.os.name != 'nt':
                link = logs / 'diagnostic'
                link.symlink_to(record)
                with self.assertRaisesRegex(ValueError, 'linked'):
                    ci.verify_candidate_upload_tree(workspace, evidence)
                link.unlink()
                link.hardlink_to(record)
                with self.assertRaisesRegex(ValueError, 'linked'):
                    ci.verify_candidate_upload_tree(workspace, evidence)

    def test_verified_android_sync_rejects_untracked_custom_dependencies(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for location in ('src/extra', 'sibling'):
                solution = {'name': 'src', 'custom_deps': {location: 'https://example.invalid/extra.git'}}
                (root / '.gclient').write_text(f"solutions = [{solution!r}]\ntarget_os = ['android']\n")
                with self.assertRaisesRegex(ValueError, 'additional or substituted custom_deps'):
                    ci.android_gclient_profile(root / 'src', 'x64', verify_sync=True)

    def test_workflow_output_is_not_mistaken_for_dirty_source(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            def git(*args):
                return ci.git(root, *args)
            git('init', '-q'); git('config', 'user.name', 'test')
            git('config', 'user.email', 'test@example.invalid')
            (root / 'source.txt').write_text('产品输入', encoding='utf-8')
            git('add', 'source.txt'); git('commit', '-qm', '初始输入')
            (root / 'ci-evidence').mkdir()
            (root / 'ci-evidence/result.json').write_text('{}', encoding='utf-8')
            self.assertEqual(ci.product_status(root), '')
            (root / 'new-feature.txt').write_text('新增功能', encoding='utf-8')
            self.assertIn('new-feature.txt', ci.product_status(root))
            git('add', 'ci-evidence/result.json')
            with self.assertRaisesRegex(ValueError, '已跟踪'):
                ci.product_status(root)

    def test_receipt_rejects_other_artifact_or_run(self):
        value = {'artifactSha256': 'aaa', 'runId': '1',
                 'checks': dict.fromkeys(ci.REQUIRED_CHECKS, 'passed'), 'evidenceFiles': ['ui.log']}
        ci.validate_receipt(value, 'aaa', '1')
        digest = '1' * 64
        ci.validate_receipt({**value, 'androidDependenciesSha256': digest}, 'aaa', '1', digest)
        for receipt in (value, {**value, 'androidDependenciesSha256': '2' * 64}):
            with self.assertRaisesRegex(ValueError, 'androidDependenciesSha256'):
                ci.validate_receipt(receipt, 'aaa', '1', digest)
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

    def test_candidate_retirement_requires_uploadable_runtime_and_feature_logs(self):
        with tempfile.TemporaryDirectory() as directory:
            evidence = Path(directory)
            for log in ['runtime.log', 'features/device.log', '.device/logcat.txt', 'features/.logcat.txt',
                        'summary.md', 'result.json', 'features/summary.md']:
                path = evidence / log
                path.parent.mkdir(exist_ok=True)
                path.write_text('evidence')
            receipt = {'evidenceFiles': ['runtime.log'], 'featureChecks': {'test': {'file': 'features/device.log'}}}
            ci.verify_uploadable_evidence(receipt, evidence)
            ci.verify_uploadable_evidence({**receipt, 'evidenceFiles': ['features/summary.md']}, evidence)
            for hidden in ('.device/logcat.txt', 'features/.logcat.txt'):
                with self.subTest(hidden=hidden):
                    with self.assertRaisesRegex(ValueError, '可见的相对验收日志路径'):
                        ci.verify_uploadable_evidence({**receipt, 'evidenceFiles': [hidden]}, evidence)
                    with self.assertRaisesRegex(ValueError, '可见的相对验收日志路径'):
                        ci.verify_uploadable_evidence({**receipt, 'featureChecks': {'test': {'file': hidden}}}, evidence)
            for reserved in ('summary.md', 'result.json', 'Summary.MD', 'Result.JSON'):
                with self.assertRaisesRegex(ValueError, '工作流保留路径'):
                    ci.verify_uploadable_evidence({**receipt, 'evidenceFiles': [reserved]}, evidence)
                with self.assertRaisesRegex(ValueError, '工作流保留路径'):
                    ci.verify_uploadable_evidence({**receipt, 'featureChecks': {'test': {'file': reserved}}}, evidence)
            for anchored in (r'\logs\runtime.log', r'C:runtime.log'):
                with self.assertRaisesRegex(ValueError, '可见的相对验收日志路径'):
                    ci.verify_uploadable_evidence({**receipt, 'evidenceFiles': [anchored]}, evidence)

    def test_candidate_summary_replaces_the_path_without_changing_a_linked_log(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(ci.os.environ, {}, clear=True):
            evidence = Path(directory)
            log = evidence / 'runtime.log'
            log.write_text('validated evidence')
            ci.os.link(log, evidence / 'summary.md')
            ci.summary(evidence)
            self.assertEqual(log.read_text(encoding='utf-8'), 'validated evidence')
            self.assertIn('Chromium 候选证据', (evidence / 'summary.md').read_text(encoding='utf-8'))

    def test_candidate_requires_the_same_regular_artifact_after_acceptance(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            artifact = root / 'candidate.apk'
            artifact.write_bytes(b'accepted')
            digest = ci.sha256(artifact)
            ci.verify_accepted_artifact(artifact, digest)
            artifact.write_bytes(b'changed')
            with self.assertRaisesRegex(ValueError, '候选产物在验收期间发生变化'):
                ci.verify_accepted_artifact(artifact, digest)
            artifact.unlink()
            with self.assertRaisesRegex(ValueError, '候选产物在验收期间发生变化'):
                ci.verify_accepted_artifact(artifact, digest)
            if ci.os.name != 'nt':
                original = root / 'accepted.apk'
                original.write_bytes(b'accepted')
                artifact.symlink_to(original)
                with self.assertRaisesRegex(ValueError, '候选产物在验收期间发生变化'):
                    ci.verify_accepted_artifact(artifact, digest)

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

    def test_shared_lab_adb_only_queries_existing_server(self):
        with tempfile.TemporaryDirectory() as directory, socket.socket() as server:
            server.bind(('127.0.0.1', 0))
            server.listen()
            server.settimeout(5)
            root = Path(directory)
            requests = []

            def serve():
                with server.accept()[0] as connection, connection.makefile('rb') as stream:
                    connection.settimeout(5)
                    requests.append(stream.read(16))
                    connection.sendall(b'OKAY00040029')

            worker = threading.Thread(target=serve)
            worker.start()
            try:
                with (patch.dict(os.environ, {'ADB_SERVER_SOCKET': f'tcp:{server.getsockname()[1]}'}),
                      patch.object(subprocess, 'check_output', return_value='Android Debug Bridge version 1.0.41\n') as adb):
                    device_env = ci.check_lab_adb({'androidAdb': sys.executable}, root)
                    verified = str(Path(sys.executable).resolve())
                    adb.assert_called_once_with([verified, 'version'], text=True, timeout=5)
                    self.assertEqual(device_env['AEGIS_ANDROID_ADB'], verified)
                    self.assertEqual(device_env['ADB_SERVER_SOCKET'], f'tcp:{server.getsockname()[1]}')
                    self.assertEqual(device_env['PATH'].split(os.pathsep)[0], str(Path(verified).parent))
            finally:
                worker.join(6)
            self.assertFalse(worker.is_alive())
            self.assertEqual(requests, [b'000chost:version'])
            self.assertEqual((root / 'adb-preflight.log').read_text().strip(), 'host:version 0029')

    def test_offline_lab_adb_fails_without_starting_a_server(self):
        with tempfile.TemporaryDirectory() as directory, socket.socket() as offline:
            offline.bind(('127.0.0.1', 0))
            with (patch.dict(os.environ, {'ADB_SERVER_SOCKET': f'tcp:127.0.0.1:{offline.getsockname()[1]}'}),
                  patch.object(subprocess, 'Popen', side_effect=AssertionError('ADB launcher invoked')),
                  self.assertRaisesRegex(RuntimeError, 'lab-managed ADB')):
                ci.check_lab_adb({}, Path(directory))
            self.assertFalse((Path(directory) / 'adb-preflight.log').exists())

    def test_remote_device_service_skips_adb_probe(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(socket, 'create_connection', side_effect=AssertionError):
            ci.check_lab_adb({'androidAdb': None}, Path(directory))
            self.assertFalse((Path(directory) / 'adb-preflight.log').exists())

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

    def test_provenance_reads_original_git_objects(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            ci.git(root, 'init', '-q')
            for name in ('original', 'alternate'):
                (root / name).write_text(name)
            original = ci.git(root, 'hash-object', '-w', 'original')
            alternate = ci.git(root, 'hash-object', '-w', 'alternate')
            ci.git(root, 'replace', original, alternate)
            self.assertEqual(ci.git(root, 'cat-file', 'blob', original), 'original')

    def test_git_keeps_literal_arguments_and_isolated_environment_without_shell(self):
        # argv 和隔离环境原样传入；命令中的元字符不能被包装成 shell 文本。
        executable = ci.git_executable()
        environment = {'GIT_NO_LAZY_FETCH': '1'}
        with patch.object(ci.subprocess, 'check_output', return_value='value\n') as output:
            self.assertEqual(ci.git('repo & data', 'rev-parse', 'HEAD^{tree}', env=environment, timeout=30), 'value')
        output.assert_called_once_with(
            [executable, '--no-replace-objects', '-C', 'repo & data', 'rev-parse', 'HEAD^{tree}'],
            env=environment, text=True, encoding='utf-8', shell=False, timeout=30)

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

    def test_pinned_browser_input_bytes_survive_autocrlf_checkout(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            src, checkout = root / 'export', root / 'checkout'
            src.mkdir()
            def git(*args):
                return ci.git(src, *args)
            git('init', '-q'); git('config', 'user.name', 'CI test')
            git('config', 'user.email', 'ci@example.invalid')
            git('config', 'core.autocrlf', 'false')
            (src / 'value').write_bytes(b'base\n')
            git('add', 'value'); git('commit', '-qm', 'base')
            (src / 'value').write_bytes(b'fixed\n')
            git('commit', '-qam', 'fix')
            mail = subprocess.check_output(
                [ci.git_executable(), '-C', str(src), 'format-patch', '-1', '--stdout'])
            (src / '.gitattributes').write_bytes((ci.ROOT / '.gitattributes').read_bytes())
            asset = 'apps/browser/overlay/components/webui/version/resources/aegis_product_logo.svg'
            inputs = {'apps/browser/patches/fix.patch': mail,
                      'apps/browser/patches/v8/fix.patch': mail,
                      asset: (ci.ROOT / asset).read_bytes()}
            for name, data in inputs.items():
                destination = src / name
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(data)
            git('add', '.gitattributes', *inputs); git('commit', '-qm', 'export pinned browser inputs')
            # Reproduce the Windows host setting at initial checkout, before any
            # consumer can normalize or interpret the exported patch stream.
            subprocess.run([ci.git_executable(), '-c', 'core.autocrlf=true', 'clone',
                            '-q', str(src), str(checkout)], check=True, shell=False)
            for name, data in inputs.items():
                with self.subTest(path=name):
                    self.assertEqual((checkout / name).read_bytes(), data)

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
            ci.git(product, 'commit', '--allow-empty', '-qm', 'common product ancestor')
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
            outgoing_product = ci.git(product, 'rev-parse', 'HEAD')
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

                incoming_product = ci.git(product, 'rev-parse', 'HEAD')
                ci.git(product, 'checkout', '-q', '--detach', outgoing_product + '^')
                ci.git(product, 'checkout', incoming_product, '--', 'apps/browser')
                ci.git(product, 'commit', '-qm', 'upstream product inputs')
                upstream_product = ci.git(product, 'rev-parse', 'HEAD')
                # The accepted product inputs exist on another branch but are not ancestors yet.
                with self.assertRaisesRegex(ValueError, 'authenticated outgoing patch series'):
                    ci.verify_sync_v8(source, patches, incoming)

                # Keep the incoming inputs in the backflow and put the accepted inputs on its second parent.
                ci.git(product, 'merge', '--no-ff', '-s', 'ours', '-qm', 'backflow', outgoing_product)
                backflow_product = ci.git(product, 'rev-parse', 'HEAD')
                with self.subTest(product_revision='backflow head'):
                    ci.verify_sync_v8(source, patches, incoming)
                ci.git(product, 'checkout', '-q', '--detach', upstream_product)
                ci.git(product, 'merge', '--no-ff', '-qm', 'GitHub merge of backflow PR', backflow_product)
                self.assertEqual(ci.git(product, 'rev-parse', 'HEAD^2^2'), outgoing_product)
                with self.subTest(product_revision='merged backflow PR'):
                    ci.verify_sync_v8(source, patches, incoming)
                self.assertEqual(ci.git(source, 'rev-parse', 'HEAD'), outgoing_chromium)
                self.assertEqual(ci.git(v8, 'rev-parse', 'HEAD'), outgoing_v8)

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
                    idx = command.index('-C')
                    repo = Path(command[idx + 1])
                    replayed.add(repo)
                    expected = ['-c', 'safe.directory=']
                    if trust[repo]:
                        expected += ['-c', f'safe.directory={repo.as_posix()}']
                    self.assertEqual(command[idx + 2:idx + 2 + len(expected)], expected)
                    self.assertNotEqual(command[idx + 2 + len(expected)], '-c')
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
            result = json.loads((evidence / 'result.json').read_text(encoding='utf-8'))
            self.assertEqual(result['status'], 'failed')
            self.assertFalse(result['releaseReady'])
            self.assertEqual(result['runtimeAcceptance'], 'pending')

    @unittest.skipIf(ci.os.name == 'nt', 'Android 候选使用 Linux 工具')
    def test_android_candidate_rejects_linked_or_inherited_v8_roots(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            source = root / 'src'
            source.mkdir()
            ci.git(source, 'init', '-q')
            other = root / 'other'
            other.mkdir()
            ci.git(other, 'init', '-q')
            v8 = source / 'v8'
            v8.symlink_to(other, target_is_directory=True)
            with self.assertRaisesRegex(ValueError, 'real, independent V8 checkout'):
                ci.require_android_v8_checkout(source)
            v8.unlink()
            v8.mkdir()
            with self.assertRaisesRegex(ValueError, 'real, independent V8 checkout'):
                ci.require_android_v8_checkout(source)
            ci.git(v8, 'init', '-q')
            ci.require_android_v8_checkout(source)

    @unittest.skipIf(ci.os.name == 'nt', 'Android 候选使用 Linux 工具')
    def test_android_candidate_rejects_symlinked_output_roots(self):
        for relative in ('out', 'out/AegisAndroidCandidate', 'out/AegisAndroidCandidate/apks/ChromePublic.apk',
                         'out/AegisAndroidCandidate/apks/ChromePublic.apk.idsig'):
            with self.subTest(relative=relative), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                output = root / 'src/out/AegisAndroidCandidate'
                link = root / 'src' / relative
                link.parent.mkdir(parents=True)
                target = root / 'existing'
                target.mkdir()
                link.symlink_to(target, target_is_directory=True)
                with self.assertRaisesRegex(ValueError, re.escape(str(link))):
                    ci.require_android_candidate_paths(output)
                self.assertEqual(list(target.iterdir()), [])

    def test_android_native_trial_rejects_mismatched_host_before_source_access(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / 'config.json'
            config.write_text(json.dumps({'sourceRoot': str(root / 'missing')}))
            commit = '1' * 40
            for host, runner, error in (('aarch64', 'X64', 'host architecture is aarch64'),
                                        ('x86_64', 'ARM64', 'runner architecture is ARM64')):
                with (self.subTest(host=host, runner=runner),
                      patch.dict(ci.os.environ, {'AEGIS_CI_CONFIG': str(config), 'GITHUB_SHA': commit,
                                                 'AEGIS_ANDROID_CANDIDATE_HOST_ARCH': 'x86_64', 'RUNNER_ARCH': runner}),
                      patch.object(ci, 'product_status', return_value=''),
                      patch.object(ci, 'git', side_effect=lambda *args, binary=False: b'contract' if binary else commit),
                      patch.object(ci.contract, 'load', return_value=({'features': []}, hashlib.sha256(b'contract').hexdigest())),
                      patch.object(ci.platform, 'machine', return_value=host)):
                    with self.assertRaisesRegex(ValueError, f'{error}, expected x86_64'):
                        ci.build('android', root / 'evidence')
                result = json.loads((root / 'evidence/result.json').read_text(encoding='utf-8'))
                self.assertEqual((result['status'], result['hostArchitecture'], result['expectedHostArchitecture']),
                                 ('failed', host, 'x86_64'))

    def test_android_candidate_rejects_stale_feature_contract_before_source_access(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / 'config.json'
            config.write_text('{}')
            commit = '1' * 40
            with (patch.dict(ci.os.environ, {'AEGIS_CI_CONFIG': str(config), 'GITHUB_SHA': commit}),
                  patch.object(ci, 'product_status', return_value=''),
                  patch.object(ci, 'git', side_effect=lambda *args, binary=False: b'current' if binary else commit),
                  patch.object(ci.contract, 'load', return_value=({'features': []}, hashlib.sha256(b'stale').hexdigest()))):
                with self.assertRaisesRegex(ValueError, 'Android release feature contract differs'):
                    ci.build('android', root / 'evidence')
            self.assertEqual(json.loads((root / 'evidence/result.json').read_text(encoding='utf-8'))['status'], 'failed')

    def test_android_gitlink_exclusions_follow_active_gclient_profile(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            source = root / 'src'
            v8 = source / 'v8'
            v8.mkdir(parents=True)
            for checkout in (source, v8):
                ci.git(checkout, 'init', '-q')
                ci.git(checkout, '-c', 'user.name=CI test', '-c', 'user.email=ci@example.invalid',
                       'commit', '--allow-empty', '--no-gpg-sign', '-qm', 'Base')
            pin = ci.git(v8, 'rev-parse', 'HEAD')
            paths = ['third_party/wayland-protocols/gtk', 'third_party/wayland-protocols/kde']
            gperf = 'third_party/gperf'
            modules = source / '.gitmodules'
            for path in [*paths, gperf]:
                ci.git(source, 'update-index', '--add', '--cacheinfo', f'160000,{pin},{path}')
                ci.git(source, 'config', '-f', str(modules), f'submodule.{path}.path', path)
                condition = 'checkout_win' if path == gperf else 'checkout_linux'
                ci.git(source, 'config', '-f', str(modules), f'submodule.{path}.gclient-condition', condition)
            ci.git(source, 'update-index', '--add', '--cacheinfo', f'160000,{pin},v8')
            ci.git(source, 'add', '.gitmodules')
            deps = source / 'DEPS'
            gperf_package = 'infra/3pp/tools/gperf/'
            original_deps = (f'# {gperf_package}${{{{platform}}}}\n'
                             "gclient_gn_args_file = 'src/build/config/gclient_args.gni'\n"
                             "gclient_gn_args = ['android_ndk_version', 'checkout_android', 'checkout_openxr']\n"
                             "vars = {'android_ndk_version': Str('NDK'), 'checkout_android': False,\n"
                             "        'checkout_openxr': 'checkout_win or checkout_linux or checkout_android'}\n").encode()
            deps.write_bytes(original_deps)
            gn_file = source / 'build/config/gclient_args.gni'
            gn_file.parent.mkdir(parents=True)
            expected_gn = (b"# Generated from 'DEPS'\n"
                           b'android_ndk_version = "NDK"\ncheckout_android = true\ncheckout_openxr = true')
            gn_file.write_bytes(expected_gn)
            (source / '.gitignore').write_bytes(b'/build/config/gclient_args.gni\n')
            ci.git(source, 'add', 'DEPS', '.gitignore')
            tool = source / 'tool.sh'
            if ci.os.name != 'nt':
                tool.write_text('#!/bin/sh\n')
                tool.chmod(0o755)
                ci.git(source, 'add', '--chmod=+x', 'tool.sh')
                link = source / 'tool-link'
                link.symlink_to(tool.name)
                ci.git(source, 'add', '--', link.name)
            ci.git(source, '-c', 'user.name=CI test', '-c', 'user.email=ci@example.invalid',
                   'commit', '--no-gpg-sign', '-qm', 'Pin dependencies')
            gclient = root / '.gclient'
            sync_marker = root / '.aegis-android-sync-architecture'
            pinned = ci.read_committed_android_pin(ci.BROWSER, ci.git(ci.BROWSER, 'rev-parse', 'HEAD'))['commit']
            exclusions = {f'src/{path}': None for path in paths}
            for entries, missing in (({}, paths[0]), ({f'src/{paths[0]}': None}, paths[1]), (exclusions, None)):
                solutions = [{'name': 'src', 'custom_deps': entries}]
                gclient.write_text(f"target_os = ['android']\nsolutions = {solutions!r}\n")
                sync_marker.write_text(ci.android_sync_record(source, 'x64', pinned))
                if missing:
                    with self.assertRaisesRegex(ValueError, 'Missing required Android Git dependency: '
                                                + re.escape(str(source / missing))):
                        ci.android_dependency_digest(source, ci.BROWSER)
                else:
                    self.assertRegex(ci.android_dependency_digest(source, ci.BROWSER), r'^[0-9a-f]{64}$')
            (source / gperf / 'cipd').mkdir(parents=True)
            original_config = gclient.read_text()
            digest = ci.android_dependency_digest(source, ci.BROWSER)
            orderfile = 'src/chrome/android/orderfiles/arm64:chromium/chrome/android/orderfiles/arm64'
            gclient.write_text(original_config + f"\nsolutions[0]['custom_deps'][{orderfile!r}] = None\n")
            with self.assertRaisesRegex(ValueError, 'dependency selection'):
                ci.android_dependency_digest(source, ci.BROWSER)
            sync_marker.write_text(ci.android_sync_record(source, 'x64', pinned))
            self.assertNotEqual(ci.android_dependency_digest(source, ci.BROWSER), digest)
            gclient.write_text(original_config)
            sync_marker.write_text(ci.android_sync_record(source, 'x64', pinned))
            self.assertRegex(ci.android_dependency_digest(source, ci.BROWSER), r'^[0-9a-f]{64}$')
            gn_file.write_bytes(expected_gn.replace(b'"NDK"', b'"stale-NDK"'))
            with self.assertRaisesRegex(ValueError, 'Generated Android gclient GN configuration differs'):
                ci.android_dependency_digest(source, ci.BROWSER)
            gn_file.unlink()
            with self.assertRaisesRegex(ValueError, 'Missing or unsafe generated Android gclient GN configuration'):
                ci.android_dependency_digest(source, ci.BROWSER)
            original_gclient = gclient.read_bytes()
            overridden = [{'name': 'src', 'custom_vars': {'android_ndk_version': 'wrong-NDK'},
                           'custom_deps': exclusions}]
            gclient.write_text(f"target_os = ['android']\nsolutions = {overridden!r}\n")
            gn_file.write_bytes(expected_gn.replace(b'"NDK"', b'"wrong-NDK"'))
            with (patch.object(ci, 'read_committed_android_pin', return_value={'commit': ci.git(source, 'rev-parse', 'HEAD')}),
                  self.assertRaisesRegex(ValueError, 'Android tool override differs from pinned DEPS: android_ndk_version')):
                ci.android_dependency_digest(source, ci.BROWSER)
            gclient.write_bytes(original_gclient)
            gn_file.write_bytes(expected_gn)
            ci.git(source, 'update-index', '--skip-worktree', 'DEPS')
            deps.write_bytes(original_deps.replace(b'${{platform}}', b'linux-amd64', 1))
            with patch.object(ci.platform, 'machine', return_value='aarch64'):
                with self.assertRaisesRegex(ValueError, 'Android tracked build input bytes differ from HEAD'):
                    ci.android_dependency_digest(source, ci.BROWSER)
            sync_marker.write_text('aarch64\n')
            with self.assertRaisesRegex(ValueError, 'Android builds require an x64 gclient sync record'):
                ci.android_dependency_digest(source, ci.BROWSER)
            sync_marker.write_text(ci.android_sync_record(source, 'x64', pinned))
            ci.git(source, 'update-index', '--no-skip-worktree', 'DEPS')
            ci.git(source, 'restore', '--', 'DEPS')
            if ci.os.name != 'nt':
                ci.git(source, 'config', 'core.autocrlf', 'true')
                original_script = tool.read_bytes()
                tool.write_bytes(original_script.replace(b'\n', b'\r\n'))
                ci.git(source, 'add', '--renormalize', '--', 'tool.sh')
                self.assertEqual(ci.git(source, 'status', '--porcelain', '--', 'tool.sh'), '')
                with self.assertRaisesRegex(ValueError, 'bytes differ from HEAD'):
                    ci.android_dependency_digest(source, ci.BROWSER)
                tool.write_bytes(original_script)
                ci.git(source, 'config', 'core.autocrlf', 'false')
                ci.git(source, 'add', '--', 'tool.sh')
                ci.git(source, 'config', 'core.fileMode', 'false')
                tool.chmod(0o644)
                self.assertEqual(ci.git(source, 'status', '--porcelain', '--', 'tool.sh'), '')
                with self.assertRaisesRegex(ValueError, 'Android source or Git dependencies differ'):
                    ci.android_dependency_digest(source, ci.BROWSER)
                tool.chmod(0o755)
                ci.git(source, 'config', 'core.symlinks', 'false')
                link.unlink()
                link.write_text(tool.name)
                self.assertEqual(ci.git(source, 'status', '--porcelain', '--', link.name), '')
                with self.assertRaisesRegex(ValueError, 'Android tracked symlink is not a symlink on disk'):
                    ci.android_dependency_digest(source, ci.BROWSER)
                link.unlink()
                link.symlink_to(tool.name)
            with gclient.open('a') as config:
                config.write('target_os += ["win"]\n')
            sync_marker.write_text(ci.android_sync_record(source, 'x64', pinned))
            with self.assertRaisesRegex(ValueError, 'Android Git dependency is populated without a Git checkout: '
                                        + re.escape(str(source / gperf))):
                ci.android_dependency_digest(source, ci.BROWSER)

    def test_android_gclient_selection_handles_addition_and_rejects_unsupported_updates(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            gclient = root / '.gclient'
            gclient.write_text('import os\ncache_dir = os.path.expanduser("~/chromium")\n'
                               'cache_dir = os.path.join(os.environ["HOME"], "cache")\n'
                               'cache_suffix = "git-cache"\n'
                               'cache_dir = os.path.join(os.path.expanduser("~"), cache_suffix)\n'
                               'mirror = "https://example.invalid/chromium"\n'
                               'solutions = [{"name": "src", "url": mirror}]\n'
                               'target_os = ["linux"]\n'
                               'cache_mode = "local"\n'
                               'if cache_mode == "local" and os.path.isdir(cache_suffix):\n'
                               '    cache_dir = "/cache"\n'
                               'elif os.environ.get("GIT_CACHE_PATH"):\n'
                               '    cache_dir = os.environ.get("GIT_CACHE_PATH")\n'
                               'else:\n    cache_dir = None\n')
            desktop, _ = ci.android_gclient_profile(root / 'src', 'x64', require_android=False)
            self.assertFalse(desktop['checkout_android'])
            gclient.write_text('import os as target_os\n')
            with self.assertRaisesRegex(ValueError, 'Unsupported gclient selection import'):
                ci.android_gclient_profile(root / 'src', 'x64', require_android=False)
            initial = 'target_os = []\ntarget_cpu = ["x64"]\ncache_root = "/cache"\ncache_dir = cache_root\n'
            gclient.write_text(initial + 'cache_dir = "/cache"\ncache_dir += "/chromium"\n'
                               'target_os += ["android"]\ntarget_cpu += ["arm64"]\n')
            profile, _ = ci.android_gclient_profile(root / 'src', 'x86_64')
            for key in ('checkout_linux', 'checkout_android', 'checkout_x64', 'checkout_arm64'):
                self.assertTrue(profile[key])
            for unsupported in ('target_os.append("android")\n',
                                'if cache_enabled:\n    target_os = ["android"]\n',
                                'if cache_enabled:\n    alias = target_os\n',
                                'if os.path.isdir(target_os):\n    cache_dir = "/cache"\n',
                                'if os.system("true"):\n    cache_dir = "/cache"\n'):
                with self.subTest(unsupported=unsupported):
                    gclient.write_text(initial + unsupported)
                    with self.assertRaisesRegex(ValueError, 'Unsupported gclient selection statement'):
                        ci.android_gclient_profile(root / 'src', 'x86_64')
            for disabled in ('', 'target_os = ["linux"]\n',
                             'target_os = ["android"]\nsolutions = [{"name": "src", '
                             '"custom_vars": {"checkout_android": "False"}}]\n'):
                gclient.write_text(disabled)
                with self.assertRaisesRegex(ValueError, 'Android dependencies require checkout_android'):
                    ci.android_gclient_profile(root / 'src', 'x86_64')
            gclient.write_text('target_os = ["android"]\n')
            arm, _ = ci.android_gclient_profile(root / 'src', 'aarch64')
            x64, _ = ci.android_gclient_profile(root / 'src', 'x86_64')
            self.assertEqual(arm['host_cpu'], 'arm64')
            self.assertEqual(x64['host_cpu'], 'x64')
            self.assertTrue(arm['checkout_arm64'])
            self.assertFalse(arm['checkout_x64'])
            self.assertFalse(x64['checkout_arm64'])
            self.assertTrue(x64['checkout_x64'])
            with gclient.open('a') as config:
                config.write('target_cpu = ["x64"]\n')
            mixed, _ = ci.android_gclient_profile(root / 'src', 'aarch64')
            self.assertTrue(mixed['checkout_arm64'])
            self.assertTrue(mixed['checkout_x64'])

    def test_gclient_allows_named_read_only_inputs_to_cache_paths(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / '.gclient'
            cache_setting = ('import os\n'
                             'cache_base = os.path.abspath(os.path.expanduser("~/.cache"))\n'
                             'cache_dir = os.path.join(cache_base, "chromium")\n')
            for selection_only in (True, False):
                with self.subTest(selection_only=selection_only):
                    config.write_text(cache_setting + 'target_os = ["linux"]\n')
                    self.assertEqual(ci.read_gclient_configuration(config, selection_only)['target_os'], ['linux'])
                    config.write_text(cache_setting + 'target_os = [cache_base]\n')
                    with self.assertRaisesRegex(ValueError, 'requires a literal value'):
                        ci.read_gclient_configuration(config, selection_only)

    def test_gclient_rejects_side_effects_in_ignored_assignment_values(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / '.gclient'
            for assignment in ('loaded = globals().update(shared_settings)',
                               'cache_dir += set_options()',
                               'cache_dir = os.path.join(os.system("true"), "cache")',
                               'cache_dir = (target_os := ["android"])',
                               'solutions = [{"name": "src", "url": set_options()}]'):
                config.write_text('cache_dir = "cache"\n' + assignment + '\n')
                for selection_only in (True, False):
                    with self.subTest(assignment=assignment, selection_only=selection_only):
                        with self.assertRaisesRegex(ValueError, 'Unsupported gclient selection statement'):
                            ci.read_gclient_configuration(config, selection_only)

    def test_gclient_rejects_invalid_selector_value_types(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for field, invalid in (
                    ('target_os', "('android')"), ('target_os', "['android', None]"),
                    ('target_cpu', "'arm64'"), ('target_cpu', "['arm64', 64]"),
                    ('target_os_only', "'False'"), ('target_cpu_only', "1")):
                with self.subTest(field=field, invalid=invalid):
                    (root / '.gclient').write_text(f'{field} = {invalid}\n')
                    with self.assertRaisesRegex(ValueError, 'for gclient ' + field):
                        ci.android_gclient_profile(root / 'src', 'x64', require_android=False)

    def test_gclient_applies_literal_solution_overrides(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            gclient = root / '.gclient'
            original = ('enable_pgo = True\n'
                        'solutions = [{"name": "src", "custom_vars": {"checkout_pgo_profiles": enable_pgo}, '
                        '"custom_deps": {}}]\n'
                        'target_os = ["mac"]\n'
                        'solutions[0]["custom_vars"]["some_pgo_setting"] = enable_pgo\n')
            gclient.write_text(original)
            desktop, _ = ci.android_gclient_profile(root / 'src', 'x64', require_android=False)
            self.assertFalse(desktop['checkout_android'])
            self.assertTrue(desktop['checkout_pgo_profiles'])
            self.assertTrue(desktop['some_pgo_setting'])
            gclient.write_text(original + 'solutions[0]["custom_vars"]["checkout_android"] = True\n')
            with (patch.object(ci, 'read_committed_android_pin', return_value={'commit': '1' * 40}),
                  patch.object(ci, 'git', return_value='vars = {}')):
                android, _ = ci.android_gclient_profile(root / 'src', 'x64', verify_sync=True)
            self.assertTrue(android['checkout_android'])

    def test_desktop_selection_skips_non_android_expressions(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            gclient = root / '.gclient'
            config = ('import os\ntarget_os = ["mac"]\n'
                      'if os.getenv("UNIVERSAL"):\n    target_cpu = ["arm64", "x64"]\n'
                      'else:\n    target_cpu = [os.getenv("DESKTOP_ARCH", "arm64")]\n'
                      'solutions = [{"name": "src", "custom_vars": '
                      '{"checkout_pgo_profiles": os.getenv("PGO") == "1"}}]\n'
                      'solutions[0]["custom_deps"] = {"src/optional": None}\n')
            gclient.write_text(config)
            desktop, _ = ci.android_gclient_profile(root / 'src', 'x64', require_android=False, selection_only=True)
            self.assertFalse(desktop['checkout_android'])
            gclient.write_text(config + 'solutions[0]["custom_vars"]["checkout_android"] = True\n')
            android, _ = ci.android_gclient_profile(root / 'src', 'x64', require_android=False, selection_only=True)
            self.assertTrue(android['checkout_android'])
            with self.assertRaises(ValueError):
                ci.android_gclient_profile(root / 'src', 'x64', verify_sync=True)

    def test_desktop_dependency_dictionary_update_preserves_selection(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / '.gclient'
            config.write_text('target_os = ["mac"]\nsolutions = [{"name":"src","custom_deps":{}}]\n'
                              'solutions[0]["custom_deps"].update({"src/optional": None})\n')
            profile, _ = ci.android_gclient_profile(root / 'src', 'x64', require_android=False, selection_only=True)
            self.assertFalse(profile['checkout_android'])

    def test_desktop_literal_variable_update_requires_known_nonselection_keys(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / '.gclient'
            initial = 'target_os = ["mac"]\nsolutions = [{"name": "src", "custom_vars": {}}]\n'
            for target in ('{"checkout_pgo_profiles": True}', '{"checkout_android": True}', 'unknown_vars'):
                config.write_text(initial + f'solutions[0]["custom_vars"].update({target})\n')
                if target == '{"checkout_pgo_profiles": True}':
                    profile, _ = ci.android_gclient_profile(root / 'src', 'x64', require_android=False, selection_only=True)
                    self.assertFalse(profile['checkout_android'])
                else:
                    with self.assertRaisesRegex(ValueError, 'Unsupported gclient selection statement'):
                        ci.android_gclient_profile(root / 'src', 'x64', require_android=False, selection_only=True)

    def test_android_sync_accepts_only_known_optional_dependency_exclusions(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            deps = dict.fromkeys(ci.ANDROID_OPTIONAL_DEPS)
            config = root / '.gclient'
            def write():
                solution = {'name': 'src', 'custom_deps': deps}
                config.write_text(f"solutions = [{solution!r}]\ntarget_os = ['android']\n")
            write()
            ci.android_gclient_profile(root / 'src', 'x64', verify_sync=True)
            # Chromium 158 DEPS uses a package suffix distinct from its install directory.
            orderfiles = {'src/android_webview/tools/orderfiles/arm64': {
                'packages': [{'package': 'chromium/android_webview/tools/orderfiles/arm64_webview_pgo'}]}}
            for directory, entry in orderfiles.items():
                self.assertIn(directory + ':' + entry['packages'][0]['package'], deps)
            deps['src/third_party/android_build_tools/aapt2:chromium/tools/aapt2'] = None
            write()
            with self.assertRaisesRegex(ValueError, 'unapproved custom_deps'):
                ci.android_gclient_profile(root / 'src', 'x64', verify_sync=True)

    def test_gclient_literal_solution_replacements_match_inline_fields(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            gclient = root / '.gclient'
            config = ('target_os = ["mac"]\nsolutions = [{"name": "src"}]\n'
                      'solutions[0]["url"] = "https://example.invalid/mirror"\n')
            gclient.write_text(config + 'solutions[0]["custom_vars"] = {"checkout_pgo_profiles": False}\n')
            desktop, _ = ci.android_gclient_profile(root / 'src', 'x64', require_android=False, selection_only=True)
            self.assertFalse(desktop['checkout_android'])
            gclient.write_text(config + 'solutions[0]["custom_vars"] = {"checkout_android": True}\n')
            classified, _ = ci.android_gclient_profile(root / 'src', 'x64', require_android=False, selection_only=True)
            android, _ = ci.android_gclient_profile(root / 'src', 'x64', verify_sync=True)
            self.assertTrue(classified['checkout_android'])
            self.assertTrue(android['checkout_android'])

    def test_desktop_selection_allows_conditional_unrelated_solution_overrides(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            gclient = root / '.gclient'
            config = ('import os\ntarget_os = ["mac"]\nsolutions = [{"name": "src", "custom_vars": {}}]\n'
                      'if os.getenv("PGO"):\n    solutions[0]["custom_vars"]["checkout_pgo_profiles"] = True\n'
                      'else:\n    solutions[0]["custom_vars"]["checkout_pgo_profiles"] = False\n')
            gclient.write_text(config)
            desktop, _ = ci.android_gclient_profile(root / 'src', 'x64', require_android=False, selection_only=True)
            self.assertFalse(desktop['checkout_android'])
            for target in ('solutions[0]["custom_vars"]["checkout_android"]',
                           'solutions[0]["custom_vars"]', 'solutions[0]["name"]', 'target_os'):
                with self.subTest(target=target):
                    gclient.write_text(config + f'if os.getenv("ANDROID"):\n    {target} = True\n')
                    with self.assertRaisesRegex(ValueError, 'Unsupported gclient selection statement'):
                        ci.android_gclient_profile(root / 'src', 'x64', require_android=False, selection_only=True)

    def test_gclient_supports_null_src_override_maps(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            gclient = root / '.gclient'
            for target in ('linux', 'android'):
                with self.subTest(target=target):
                    gclient.write_text("solutions = [{'name': 'src', 'custom_vars': None, 'custom_deps': None}]\n"
                                       f"target_os = [{target!r}]\n")
                    profile, excluded = ci.android_gclient_profile(
                        root / 'src', 'x64', require_android=False, verify_sync=True)
                    self.assertEqual(profile['checkout_android'], target == 'android')
                    self.assertEqual(excluded, set())

    def test_named_platform_concatenations(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / '.gclient'
            for expression in ('platforms + ["ios"]', '["ios"] + platforms', '["ios"] + (platforms + [])'):
                config.write_text(f'platforms = ["mac"]\ntarget_os = {expression}\n')
                profile, _ = ci.android_gclient_profile(root / 'src', 'x64', require_android=False, selection_only=True)
                self.assertTrue(profile['checkout_mac'] and profile['checkout_ios'])
                self.assertFalse(profile['checkout_android'])

    def test_tool_version_overrides_use_committed_deps(self):
        with tempfile.TemporaryDirectory() as directory:
            src = Path(directory) / 'src'
            src.mkdir()
            ci.git(src, 'init', '-q')
            deps = src / 'DEPS'
            deps.write_text('vars = {"aapt2_version": "pinned", "jdk_version": Str("pinned-jdk"), '
                            '"ninja_package": "infra/ninja/", "luci_go": "pinned-luci"}\n'
                            'deps = {"src/tool": {"packages": [{"package": "infra/cas", "version": Var("luci_go")}]}}')
            ci.git(src, 'add', 'DEPS')
            ci.git(src, '-c', 'user.name=test', '-c', 'user.email=test@example.invalid',
                   'commit', '--no-gpg-sign', '-qm', 'pin')
            pin = ci.git(src, 'rev-parse', 'HEAD')
            deps.write_text('vars = {"aapt2_version": "other", "jdk_version": Str("other")}')
            with patch.object(ci, 'read_committed_android_pin', return_value={'commit': pin}):
                ci.verify_android_tool_versions(src, {'aapt2_version': 'pinned', 'jdk_version': 'pinned-jdk'})
                for name in ('aapt2_version', 'jdk_version', 'ninja_package', 'luci_go'):
                    with self.assertRaisesRegex(ValueError, name):
                        ci.verify_android_tool_versions(src, {name: 'other'})
            cold = Path(directory) / 'cold' / 'src'
            sync_source = (pin, str(src))
            ci.verify_android_tool_versions(cold, {'ninja_package': 'infra/ninja/'}, sync_source)
            self.assertFalse(cold.exists())
            with self.assertRaisesRegex(ValueError, 'ninja_package'):
                ci.verify_android_tool_versions(cold, {'ninja_package': 'other'}, sync_source)

            cold.parent.mkdir()
            config = cold.parent / '.gclient'
            config.write_text('import os\ntarget_os = ["android"]\n'
                              'solutions = [{"name": "src", "url": os.environ["CHROMIUM_SRC_URL"], '
                              '"custom_vars": {"ninja_package": "infra/ninja/"}}]\n')
            ci.android_gclient_profile(cold, 'x64', verify_sync=True, sync_source=sync_source)
            self.assertFalse(cold.exists())

    def test_recursive_tool_pins_use_child_declarations_on_warm_and_cold_sync(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            src = root / 'src'
            dawn = src / 'third_party/dawn'
            angle = src / 'third_party/angle'
            dawn.mkdir(parents=True)
            angle.mkdir(parents=True)
            for repo, declarations in ((angle, 'vars = {"vk_gl_cts_revision": "fixture-cts"}'),
                                       (dawn, 'vars = {"dawn_gn_version": "fixed"}'),
                                       (src, 'recursedeps = ["src/inactive", "src/third_party/angle", "src/third_party/dawn"]')):
                ci.git(repo, 'init', '-q')
                (repo / 'DEPS').write_text(declarations)
                if repo == src:
                    ci.git(src, 'config', '-f', '.gitmodules', 'submodule.third_party/dawn.url', str(dawn))
                    ci.git(src, 'config', '-f', '.gitmodules', 'submodule.third_party/angle.url', str(angle))
                    ci.git(src, 'config', '-f', '.gitmodules', 'submodule.inactive.path', 'inactive')
                    ci.git(src, 'config', '-f', '.gitmodules', 'submodule.inactive.gclient-condition', 'False')
                    ci.git(src, 'update-index', '--add', '--cacheinfo', '160000,' + '7' * 40 + ',inactive')
                    ci.git(src, 'add', '.gitmodules', 'third_party/angle', 'third_party/dawn')
                ci.git(repo, 'add', 'DEPS')
                ci.git(repo, '-c', 'user.name=test', '-c', 'user.email=test@example.invalid',
                       'commit', '--no-gpg-sign', '-qm', 'pinned DEPS')
            pin = ci.git(src, 'rev-parse', 'HEAD')
            (dawn / 'DEPS').write_text('vars = {"dawn_gn_version": "local"}')
            for checkout in (src, root / 'cold'):
                ci.verify_android_tool_versions(checkout, {'dawn_gn_version': 'fixed', 'vk_gl_cts_revision': 'fixture-cts'},
                                                (pin, str(src)))
                with self.assertRaisesRegex(ValueError, 'vk_gl_cts_revision'):
                    ci.verify_android_tool_versions(checkout, {'vk_gl_cts_revision': 'other'}, (pin, str(src)))
                with self.assertRaisesRegex(ValueError, 'differs from pinned DEPS'):
                    ci.verify_android_tool_versions(checkout, {'dawn_gn_version': 'local'}, (pin, str(src)))

    def test_recursive_android_tool_transport_uses_solution_override(self):
        from contextlib import contextmanager
        import ast
        source = Path('/fixture/src')
        urls = []

        @contextmanager
        def pinned(repo, pin, filename, url):
            urls.append(url)
            deps = ('recursedeps = ["src/third_party/dawn"]' if repo == source
                    else 'vars = {"dawn_gn_version": "fixed"}')
            yield repo, ast.parse(deps)

        with patch.object(ci, 'android_gitlink_plan', return_value=(set(), set(), {}, None)), \
                patch.object(ci, 'pinned_deps_file', pinned), patch.object(ci, 'git', side_effect=[
                '160000 commit ' + 'b' * 40 + '\tthird_party/dawn', 'https://mirror.invalid/dawn']):
            ci.verify_android_tool_versions(source, {'dawn_gn_version': 'fixed'},
                                            ('a' * 40, 'ssh://mirror.invalid/src'), 'ssh')
        self.assertEqual(urls, ['ssh://mirror.invalid/src', 'ssh://mirror.invalid/dawn'])

    def test_read_only_named_custom_variables(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / '.gclient'
            literal = 'settings = {"checkout_android": False}\nsolutions = [{"name": "src", "custom_vars": settings}]\n'
            config.write_text(literal)
            for selection_only in (False, True):
                profile, _ = ci.android_gclient_profile(root / 'src', 'x64', require_android=False, selection_only=selection_only)
                self.assertFalse(profile['checkout_android'])
            for change in ('settings.update({"checkout_android": True})', 'settings["checkout_android"] = True',
                           'previous = settings.pop("checkout_android")', 'alias = settings\nalias.clear()'):
                config.write_text(literal + change)
                with self.assertRaises(ValueError):
                    ci.read_gclient_configuration(config, selection_only=True)

    def test_named_platform_literals_and_unresolved_mutations(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / '.gclient'
            for literal, is_android in (("['mac']", False), ("('android',)", True)):
                config.write_text(f'platforms = {literal}\ntarget_os = platforms\n')
                for selection_only in (False, True):
                    profile, _ = ci.android_gclient_profile(
                        root / 'src', 'x64', require_android=False, selection_only=selection_only)
                    self.assertEqual(profile['checkout_android'], is_android)
                    self.assertEqual(profile['checkout_mac'], not is_android)
            for name, item in [('target_os', 'mac'), ('target_cpu', 'arm64')]:
                config.write_text(f'platforms = ["{item}"]\n{name} = []\n{name} += platforms\n')
                for selection_only in ((True, False) if name == 'target_os' else (False,)):
                    profile, _ = ci.android_gclient_profile(root / 'src', 'x64', require_android=False,
                                                            selection_only=selection_only)
                    self.assertTrue(profile[f'checkout_{item}'])
            for mutation in ('platforms += ["android"]', 'platforms.append("android")',
                             'alias = platforms\nalias += ["android"]', 'target_cpu = platforms\ntarget_cpu += ["android"]'):
                with self.subTest(mutation=mutation):
                    config.write_text('platforms = ["mac"]\ntarget_os = platforms\n' + mutation)
                    with self.assertRaises(ValueError):
                        ci.android_gclient_profile(root / 'src', 'x64', require_android=False, selection_only=True)

    def test_android_uses_solution_mirror_and_requires_original_hooks(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / 'src'
            solution = {'name': 'src', 'url': 'https://mirror.example.invalid/chromium.git@refs/heads/main',
                        'protocol_override': 'ssh', 'custom_vars': {'luci_go': 'pin'}, 'custom_hooks': []}
            config = root / '.gclient'
            config.write_text(f"target_os = ['android']\nsolutions = [{solution!r}]")
            with patch.object(ci, 'verify_android_tool_versions') as verify:
                ci.android_gclient_profile(source, 'x64', verify_sync=True, sync_source=('a' * 40, 'unused'))
                verify.assert_called_once_with(source, solution['custom_vars'], ('a' * 40, 'ssh://mirror.example.invalid/chromium.git'), 'ssh', selection=ANY)
                verify.reset_mock()
                ci.android_gclient_profile(source, 'x64', verify_sync=True, sync_source=('a' * 40, None))
                verify.assert_called_once_with(source, solution['custom_vars'], ('a' * 40, None), 'ssh', selection=ANY)
            solution['custom_hooks'] = [{'name': 'lastchange'}]
            config.write_text(f"target_os = ['android']\nsolutions = [{solution!r}]")
            with self.assertRaisesRegex(ValueError, 'unchanged Chromium DEPS hooks'):
                ci.android_gclient_profile(source, 'x64', verify_sync=True, validate_tools=False)

    def test_cold_sync_with_only_host_selectors_needs_no_local_deps(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / '.gclient').write_text(
                'import os\ntarget_os = ["android"]\n'
                'solutions = [{"name":"src", "url":os.environ["CHROMIUM_SRC_URL"], '
                '"custom_vars":{"checkout_linux":True, "checkout_x64":True}}]\n')
            with patch.object(ci, 'pinned_deps_file', side_effect=AssertionError('unnecessary DEPS lookup')):
                profile, _ = ci.android_gclient_profile(root / 'src', 'x64', verify_sync=True,
                                                        sync_source=('a' * 40, ''))
                self.assertTrue(profile['checkout_android'])

    def test_verified_sync_requires_both_host_dependency_selectors(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            base = "solutions = [{'name':'src'}]\ntarget_os=['android']\n"
            for extra in ("target_os_only=True", "target_cpu_only=True\ntarget_cpu=['arm64']",
                          "solutions[0]['custom_vars'] = {'checkout_x64': 'False'}"):
                (root / '.gclient').write_text(base + extra)
                with self.assertRaisesRegex(ValueError, 'checkout_linux and checkout_x64'):
                    ci.android_gclient_profile(root / 'src', 'x64', verify_sync=True, validate_tools=False)

    def test_android_sync_rejects_root_hooks_and_preserves_ssh_user(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / '.gclient').write_text("solutions = [{'name':'src'}]\ntarget_os=['android']\nhooks=[{'name':'local'}]\n")
            with self.assertRaisesRegex(ValueError, 'unchanged Chromium DEPS hooks'):
                ci.android_gclient_profile(root / 'src', 'x64', verify_sync=True)
        for url in ('ssh://user@mirror.test/src.git', 'user@mirror.test:src.git', 'https://mirror.test/src.git'):
            self.assertEqual(ci.gclient_repository_url(url + '@refs/heads/main'), url)
            self.assertEqual(ci.gclient_repository_url(url), url)

    def test_gclient_selection_rejects_mutable_aliases(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for configuration in (
                'mobile = target_os = []\nmobile += ["android"]\n',
                'target_os = []\nmobile = target_os\nmobile += ["android"]\n',
                'solutions = [{"name": "src"}]\nalias = [solutions]\n',
            ):
                with self.subTest(configuration=configuration):
                    (root / '.gclient').write_text(configuration)
                    with self.assertRaisesRegex(ValueError, 'Unsupported gclient selection alias'):
                        ci.android_gclient_profile(root / 'src', 'x64', require_android=False)

    @unittest.skipIf(ci.os.name == 'nt', 'Android 候选使用 Linux 工具')
    def test_android_candidate_rejects_profile_and_dependency_drift(self):
        cases = (
            ('aarch64', 'import("//internal.gni")\n', 'gn-profile.log', 'aegis_android_internal_access_options = false', None),
            ('x86_64', 'aegis_android_internal_access_options = false\n', 'gn-profile-template.log',
             'Android 基础参数不得开启内部 Access Options', None),
            ('x86_64', '', 'build.log', 'ninja failed', 'ninja'),
            ('x86_64', '', None, 'Android Git dependencies changed during compilation', 'dependencies'),
            ('x86_64', '', None, 'Android candidate GN arguments changed during compilation', 'args'),
            ('x86_64', '', 'gn-profile-after.log', 'aegis_android_internal_access_options = false', 'effective'),
            ('x86_64', '', None, 'Android candidate build did not produce an APK', 'stale'),
            ('x86_64', '', None, 'Android Chromium or V8 source changed during compilation', 'chromium-tree'),
            ('x86_64', '', None, 'Android Chromium or V8 source changed during compilation', 'v8-tree'),
            ('x86_64', '', None, 'Android Chromium or V8 source changed during compilation', 'chromium-head'),
            ('x86_64', '', None, 'Android Chromium or V8 source changed during compilation', 'v8-head'),
        )
        for host_arch, template, log, diagnostic, drift in cases:
            compile_apk = drift is not None
            with self.subTest(host=host_arch, log=log, drift=drift), tempfile.TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                root.chmod(0o755)
                source, browser, evidence = root / 'src', root / 'browser', root / 'evidence'
                coordination = root / ('.aegis-producer-site-' + 'a' * 32)
                gn = source / 'buildtools/linux64/gn'
                ninja = source / 'third_party/ninja/ninja'
                output = source / 'out/AegisAndroidCandidate'
                for path in (source, output.parent):
                    path.mkdir(parents=True, exist_ok=True)
                    path.chmod(0o755)
                coordination.mkdir(mode=0o700)
                gn.parent.mkdir(parents=True, exist_ok=True)
                ninja.parent.mkdir(parents=True, exist_ok=True)
                (root / '.aegis-cipd.lock').touch(mode=0o644)
                (source / 'BUILD.gn').touch()
                (source / 'v8').mkdir()
                (root / '.gclient').write_text('solutions = [{"name": "src"}]\ntarget_os = ["android"]\n')
                if drift == 'stale':
                    (output / 'apks').mkdir(parents=True)
                    (output / 'apks/ChromePublic.apk').write_bytes(b'previous APK')
                    (output / 'apks/ChromePublic.apk.idsig').write_bytes(b'previous signature')
                    (output / 'obj').mkdir()
                    (output / 'obj/browser.dex').write_bytes(b'previous intermediate')
                (browser / 'args').mkdir(parents=True)
                (browser / 'scripts/ci').mkdir(parents=True)
                (browser / 'scripts/ci/android_cipd.py').write_bytes(
                    (ci.BROWSER / 'scripts/ci/android_cipd.py').read_bytes())
                supervisor_contents = (ci.BROWSER / 'scripts/build_processes.py').read_text()
                (browser / 'scripts/build_processes.py').write_text('raise SystemExit(99)')
                (browser / 'scripts/build-android-access-core.sh').write_text('exit 97\n')
                (browser / 'scripts/build-android-torrent.sh').write_text('exit 0\n')
                (browser / 'scripts/verify-file-viewer-resources.py').write_text('import sys\nsys.exit(0)\n')
                verifier = ci.BROWSER / 'scripts/android-build-profile.sh'
                verifier_contents = verifier.read_bytes()
                (browser / 'scripts' / verifier.name).write_text('echo changed-helper >&2; exit 99\n')
                (browser / 'args/aegis-android.gn').write_text('android_static_analysis = false\n')
                (source / 'internal.gni').write_text(
                    'aegis_android_internal_access_options = true\n'
                    'aegis_android_access_product_channel = "alpha"\n')
                effective = {
                    'aegis_android_internal_access_options': 'false' if compile_apk else 'true',
                    'aegis_android_access_product_channel': '"debug"' if compile_apk else '"alpha"',
                    'android_channel': '"dev"',
                    'chrome_public_manifest_package': '"com.gcsa.aegis"',
                    'host_cpu': '"x64"',
                    'target_os': '"android"',
                    'target_cpu': '"arm64"',
                }
                (source / 'effective-args.json').write_text(json.dumps([
                    {'name': key, 'default': {'value': value}} for key, value in effective.items()
                ]))
                gn.write_text('#!/bin/sh\n'
                              'if [ "$1" = gen ]; then cp "$2/args.gn" generated-args.gn; exit $?; fi\n'
                              '[ "$1" = args ] && [ "$3" = --list ] && [ "$4" = --short ] &&\n'
                              '[ "$5" = --json ] && [ "$6" = -q ] &&\n'
                              'cat effective-args.json\n')
                ninja_script = '#!/bin/sh\ntouch ninja-invoked\n'
                ninja_script += 'ln "$2/../.aegis-access-input/${2##*/}/input" "$2/copy" || exit 98\n'
                if drift == 'ninja':
                    ninja_script += 'echo "ninja failed"; exit 42\n'
                if drift == 'stale':
                    ninja_script += 'test ! -e "$2/obj/browser.dex" || exit 91\n'
                if drift == 'args':
                    ninja_script += 'printf \'android_override_version_code = "999"\\n\' >> "$2/args.gn"\n'
                elif drift == 'effective':
                    ninja_script += ('sed \'s/"false"/"true"/\' effective-args.json > changed-args.json\n'
                                     'mv changed-args.json effective-args.json\n')
                elif drift in ('chromium-tree', 'v8-tree', 'chromium-head', 'v8-head'):
                    ninja_script += 'mkdir -p "$2/apks"\nprintf "new APK" > "$2/apks/ChromePublic.apk"\n'
                ninja.write_text(ninja_script)
                for tool in (gn, ninja):
                    tool.chmod(0o755)
                (evidence / 'upstream').mkdir(parents=True)
                (evidence / 'upstream/latest.json').write_text('{}')
                config = root / 'config.json'
                config.write_text(json.dumps({'sourceRoot': str(source)}))
                config.chmod(0o644)
                commit = '1' * 40
                pin = {'commit': commit, 'version': '158.0.8127.92'}
                runner_arch = 'ARM64' if host_arch == 'aarch64' else 'X64'
                def git(source_path, *args, binary=False):
                    if args == ('show', f'{commit}:./release-feature-contract.json'):
                        self.assertEqual(source_path, browser)
                        self.assertTrue(binary)
                        return b'contract'
                    if args == ('show', f'{commit}:apps/browser/args/aegis-android.gn'):
                        self.assertEqual(source_path, ci.ROOT)
                        self.assertTrue(binary)
                        return template.encode()
                    if args == ('show', f'{commit}:./args/android-delivery-version.json'):
                        self.assertEqual(source_path, browser)
                        self.assertTrue(binary)
                        return b'{"productVersion":"12.0.0.455"}'
                    if args == ('show', f'{commit}:apps/browser/scripts/build_processes.py'):
                        return supervisor_contents
                    if args == ('show', f'{commit}:apps/browser/scripts/build-android-access-core.sh'):
                        self.assertEqual(source_path, ci.ROOT)
                        self.assertTrue(binary)
                        return b'''set -eu
stage="$1/out/.aegis-access-input/${2##*/}"
if [ "${6:-}" = --cleanup ]; then
  unlink "$stage/input"
else
  mkdir -p "$stage"
  touch "$stage/input" "$2/core-built"
fi
'''
                    if args == ('show', f'{commit}:apps/browser/scripts/android-build-profile.sh'):
                        self.assertEqual(source_path, ci.ROOT)
                        self.assertTrue(binary)
                        return verifier_contents
                    if args == ('rev-parse', '--show-toplevel'):
                        return str(source_path)
                    if args == ('rev-parse', 'HEAD', 'HEAD^{tree}'):
                        checkout = 'chromium' if source_path == source else 'v8'
                        actual_commit = '2' * 40 if drift == f'{checkout}-head' else commit
                        actual_tree = 'changed-tree' if drift == f'{checkout}-tree' else 'tree'
                        return f'{actual_commit}\n{actual_tree}'
                    return commit

                with (patch.dict(ci.os.environ, {'AEGIS_CI_CONFIG': str(config), 'GITHUB_SHA': commit,
                                                 'RUNNER_NAME': 'test-android', 'RUNNER_ARCH': runner_arch}),
                      patch.object(ci, 'BROWSER', browser), patch.object(ci, 'product_status', return_value=''),
                      patch.object(ci, 'git', side_effect=git),
                      patch.object(ci.contract, 'load', return_value=({'features': []}, hashlib.sha256(b'contract').hexdigest())),
                      patch.object(ci.contract, 'validate_version', return_value=('2.0.0.1', 1)) as validate_version,
                      patch.object(ci.platform, 'system', return_value='Linux'),
                      patch.object(ci.platform, 'machine', return_value=host_arch),
                      patch.object(ci, 'committed_android_inputs', return_value=ci.nullcontext((pin, browser / 'patches'))),
                      patch.object(ci, 'candidate_pin', return_value=(pin, browser / 'patches')),
                      patch.object(ci, 'verify_repository_indexes'),
                      patch.object(ci, 'android_dependency_digest',
                                   side_effect=['before', 'after' if drift == 'dependencies' else 'before']),
                      patch.object(ci.shutil, 'disk_usage') as usage,
                      patch.object(ci, 'apply_if_base'), patch.object(ci, 'verify_tree', return_value='tree')):
                    usage.return_value.free = 200 * 1024**3
                    with self.assertRaisesRegex(RuntimeError if log else ValueError, re.escape(log or diagnostic)):
                        ci.build('android', evidence)

                validate_version.assert_called_once_with(
                    source, browser, 0, enforce_history=True, platform='android', android_args=template,
                    android_patches=browser / 'patches', android_metadata=b'{"productVersion":"12.0.0.455"}')
                self.assertEqual((evidence / 'gn-profile-input.gn').read_bytes(), template.encode())
                self.assertEqual((evidence / verifier.name).read_bytes(), verifier_contents)
                if (source / 'generated-args.gn').exists():
                    self.assertNotIn('android_static_analysis', (source / 'generated-args.gn').read_text())
                if compile_apk:
                    self.assertEqual((output / 'copy').stat().st_nlink, 1)
                self.assertEqual((output / 'core-built').exists(), compile_apk)
                self.assertEqual((source / 'ninja-invoked').exists(), compile_apk)
                if log:
                    self.assertIn(diagnostic, (evidence / log).read_text())
                self.assertEqual((evidence / 'gn.log').exists(), compile_apk or log == 'gn-profile.log')
                if compile_apk:
                    self.assertTrue((output / 'args.gn').is_file())
                self.assertFalse((evidence / 'candidate.apk').exists())
                if drift == 'stale':
                    archive, = (output / '.aegis-ci').glob('previous-build-*')
                    self.assertEqual((archive / 'apks/ChromePublic.apk').read_bytes(), b'previous APK')
                    self.assertEqual((archive / 'apks/ChromePublic.apk.idsig').read_bytes(), b'previous signature')
                    self.assertEqual((archive / 'obj/browser.dex').read_bytes(), b'previous intermediate')
                    self.assertFalse((output / 'apks/ChromePublic.apk').exists())
                if host_arch == 'aarch64':
                    self.assertIn('host_cpu = "x64"', (source / 'generated-args.gn').read_text().splitlines())
                result = json.loads((evidence / 'result.json').read_text(encoding='utf-8'))
                self.assertEqual(result['status'], 'failed')
                self.assertEqual(result['androidToolchainAttestation'], 'pending')
                self.assertFalse(result['nativeRunnerCutoverReady'])
                self.assertEqual(result['hostArchitecture'], host_arch)
                self.assertEqual(result['runnerArchitecture'], runner_arch)
                self.assertEqual(result['runnerName'], 'test-android')

    def test_summary_distinguishes_unassessed_announcements_from_checked_results(self):
        warning = '尚未核验已遭利用漏洞'
        with tempfile.TemporaryDirectory() as directory, patch.dict(ci.os.environ, {}, clear=True):
            path = Path(directory)
            for security_fields, unassessed in [
                    ({'securityAssessment': 'not-performed'}, True),
                    ({}, True),
                    ({'unresolvedExploited': []}, False),
                    ({'unresolvedExploited': [{'cves': ['fixture-CVE']}]}, False)]:
                with self.subTest(security_fields=security_fields):
                    ci.write_json(path / 'upstream/latest.json', {'status': 'checked', **security_fields})
                    ci.summary(path)
                    summary = (path / 'summary.md').read_text(encoding='utf-8')
                    self.assertEqual(warning in summary, unassessed)
                    self.assertEqual('fixture-CVE' in summary, bool(security_fields.get('unresolvedExploited')))

    def test_summary_keeps_missing_installation_explicit(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(ci.os.environ, {}, clear=True):
            path = Path(directory)
            ci.write_json(path / 'result.json', {'platform': 'android', 'status': 'failed', 'runtimeAcceptance': 'pending', 'error': 'device missing'})
            ci.summary(path)
            self.assertIn('device missing', (path / 'summary.md').read_text(encoding='utf-8'))
            self.assertIn('未执行', (path / 'summary.md').read_text(encoding='utf-8'))

    def test_upstream_monitor_avoids_stale_branch_and_evidence_cache_growth(self):
        workflow = (ci.ROOT / '.github/workflows/chromium-upstream.yml').read_text(encoding='utf-8')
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

    def test_upstream_mac_app_credentials_gate_the_write_path(self):
        workflow = (ci.ROOT / '.github/workflows/chromium-upstream.yml').read_text(encoding='utf-8')
        upgrade = workflow.split('\n  mac-upgrade-pr:', 1)[1].split('\n  mac-upstream-validation:', 1)[0]
        guard = "if: steps.credentials.outputs.ready == 'true' && needs.monitor.outputs.mac_update == 'true'"
        credentials, write_path = upgrade.split(f"      - {guard}", 1)
        self.assertNotIn('needs.monitor.outputs.mac_update', credentials)
        self.assertIn("github.repository == 'gcsagroup/aegis-browser'", credentials)
        self.assertIn("github.ref == 'refs/heads/main'", credentials)
        self.assertIn("secrets.AEGIS_MACOS_UPSTREAM_APP_PRIVATE_KEY != ''", credentials)
        for step in ('uses: actions/create-github-app-token@', 'name: 生成或复用已核对的升级 PR'):
            self.assertIn(guard, write_path.split(step, 1)[0].rsplit('\n      -', 1)[-1])
        self.assertIn("needs.mac-upgrade-pr.outputs.changed == 'true'",
                      workflow.split('\n  mac-upstream-validation:', 1)[1])

    @unittest.skipUnless(os.name == 'posix', 'The Ubuntu workflow credential preflight requires POSIX Bash')
    def test_upstream_mac_app_credential_preflight(self):
        workflow = (ci.ROOT / '.github/workflows/chromium-upstream.yml').read_text(encoding='utf-8')
        credentials = workflow.split('\n  mac-upgrade-pr:', 1)[1].split('\n      - id: credentials\n', 1)[1]
        script = credentials.split('        run: |\n', 1)[1].split('\n      - ', 1)[0]
        preflight = textwrap.dedent(script)
        for app_id, has_key, status, output in (
            ('', 'false', 0, 'ready=false\n'),
            ('123', 'false', 1, ''),
            ('', 'true', 1, ''),
            ('invalid', 'true', 1, ''),
            ('123', 'true', 0, 'ready=true\n'),
        ):
            with self.subTest(app_id=app_id, has_key=has_key), tempfile.TemporaryDirectory() as directory:
                summary, outputs = (Path(directory) / name for name in ('summary', 'outputs'))
                outputs.touch()
                result = subprocess.run(['bash', '-e', '-c', preflight], encoding='utf-8', capture_output=True,
                                        env={**os.environ, 'APP_ID': app_id, 'HAS_PRIVATE_KEY': has_key,
                                             'GITHUB_OUTPUT': str(outputs), 'GITHUB_STEP_SUMMARY': str(summary)})
                self.assertEqual(result.returncode, status, result.stdout + result.stderr)
                self.assertEqual(outputs.read_text(encoding='utf-8'), output)
                if output == 'ready=false\n':
                    self.assertIn('Mac 自动更新尚未配置', summary.read_text(encoding='utf-8'))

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
        workflow = (ci.ROOT / '.github/workflows/chromium-candidate.yml').read_text(encoding='utf-8')
        trigger = workflow.split('permissions:', 1)[0]
        self.assertIn('workflow_dispatch:', trigger)
        self.assertNotIn('\n  push:', trigger)

    @unittest.skipIf(ci.os.name == 'nt', 'POSIX private snapshot verification')
    def test_android_private_inputs_api_v2_admits_sync_and_verifies_private_deps_and_gcs(self):
        import fcntl
        import android_build_snapshot as snapshots
        import android_cipd as cipd

        self.assertEqual(ci.ANDROID_PRIVATE_INPUTS_API, 2)
        with patch.object(snapshots, 'trusted_program', side_effect=str):
            driver = snapshots.require_product_verifier()
        self.assertEqual(driver['ANDROID_PRIVATE_INPUTS_API'], 2)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            root.chmod(0o755)
            browser = root / 'browser'
            (browser / 'ci-pins').mkdir(parents=True)
            (browser / 'config').mkdir()
            (browser / 'patches-android').mkdir()
            (browser / 'config/source-identity-excludes').write_text('')
            ci.git(browser, 'init', '-q')
            ci.git(browser, 'config', 'user.name', 'Fixture')
            ci.git(browser, 'config', 'user.email', 'fixture@example.invalid')

            site = root / 'site'
            src = site / 'src'
            v8 = src / 'v8'
            dep = src / 'third_party/fixture_dep'
            coordination = site / ('.aegis-producer-site-' + 'b' * 32)
            for path in (site, src, v8, dep):
                path.mkdir(parents=True)
                path.chmod(0o755)
            coordination.mkdir(mode=0o700)
            lock_file = site / '.aegis-cipd.lock'
            lock_file.touch(mode=0o644)

            for repo, filename, content in ((v8, 'v8.txt', 'v8-base\n'), (dep, 'dep.txt', 'dep-v1\n')):
                ci.git(repo, 'init', '-q')
                ci.git(repo, 'config', 'user.name', 'Fixture')
                ci.git(repo, 'config', 'user.email', 'fixture@example.invalid')
                (repo / filename).write_text(content)
                ci.git(repo, 'add', filename)
                ci.git(repo, 'commit', '-qm', 'init')
            v8_rev = ci.git(v8, 'rev-parse', 'HEAD')
            dep_rev = ci.git(dep, 'rev-parse', 'HEAD')

            archives = root / 'gcs-archives'
            archives.mkdir(mode=0o755)

            def make_tar(name, rel_file, body):
                buf = io.BytesIO()
                with tarfile.open(fileobj=buf, mode='w:gz') as tf:
                    info = tarfile.TarInfo(name=rel_file)
                    raw = body.encode('utf-8')
                    info.size = len(raw)
                    info.mode = 0o755
                    tf.addfile(info, io.BytesIO(raw))
                    link = tarfile.TarInfo(name='bin/alias')
                    link.type = tarfile.SYMTYPE
                    link.linkname = Path(rel_file).name
                    tf.addfile(link)
                data = buf.getvalue()
                digest = hashlib.sha256(data).hexdigest()
                (archives / digest).write_bytes(data)
                return name, digest, len(data)

            def make_zip(name, rel_file, body):
                buf = io.BytesIO()
                with zipfile.ZipFile(buf, 'w') as zf:
                    info = zipfile.ZipInfo(rel_file)
                    info.external_attr = 0o100644 << 16
                    zf.writestr(info, body.encode('utf-8'))
                data = buf.getvalue()
                digest = hashlib.sha256(data).hexdigest()
                (archives / digest).write_bytes(data)
                return name, digest, len(data)

            def make_sysroot_tar():
                buf = io.BytesIO()
                with tarfile.open(fileobj=buf, mode='w:gz') as tf:
                    payload = b'/* sysroot */\n'
                    reg = tarfile.TarInfo('./usr/include/stdio.h')
                    reg.size = len(payload)
                    reg.mode = 0o644
                    tf.addfile(reg, io.BytesIO(payload))
                    dot = tarfile.TarInfo('./.clang-format')
                    dot.size = 4
                    dot.mode = 0o644
                    tf.addfile(dot, io.BytesIO(b'---\n'))
                    hard = tarfile.TarInfo('./usr/include/stdio_alias.h')
                    hard.type = tarfile.LNKTYPE
                    hard.linkname = 'usr/include/stdio.h'
                    tf.addfile(hard)
                data = buf.getvalue()
                digest = hashlib.sha256(data).hexdigest()
                (archives / digest).write_bytes(data)
                return digest, len(data)

            clang_obj, clang_sha, clang_size = make_tar('Linux_x64/clang-llvmorg-fixture.tgz', 'bin/clang', '#!/bin/sh\n')
            rt_obj, rt_sha, rt_size = make_tar(
                'Linux_x64/clang-android-runtime-library-llvmorg-fixture.tgz', 'lib/libclang_rt.a', 'rt\n')
            objdump_obj, objdump_sha, objdump_size = make_tar(
                'Linux_x64/llvmobjdump-llvmorg-fixture.tgz', 'bin/llvm-objdump', '#!/bin/sh\n')
            rust_obj, rust_sha, rust_size = make_tar('Linux_x64/rust-toolchain-fixture.tgz', 'bin/rustc', '#!/bin/sh\n')
            node_obj, node_sha, node_size = make_tar('20.0.0/node-linux-x64.tar.gz', 'bin/node', '#!/bin/sh\n')
            _, mod_sha, mod_size = make_zip('hash-named-node-modules', 'pkg/index.js', 'export default 1;\n')
            mod_obj = mod_sha
            cf_bytes = b'#!/bin/sh\necho clang-format\n'
            cf_sha = hashlib.sha256(cf_bytes).hexdigest()
            cf_size = len(cf_bytes)
            (archives / cf_sha).write_bytes(cf_bytes)
            sysroot = dict(snapshots.LINUX_HOST_SYSROOT)
            sys_sha, sys_size = make_sysroot_tar()
            sysroot.update(objectName=sys_sha, sha256=sys_sha, size=sys_size)

            deps_source = f"""
vars = {{
    'checkout_android': False,
    'checkout_x64': False,
}}
gclient_gn_args_file = 'src/build/config/gclient_args.gni'
gclient_gn_args = ['checkout_android', 'checkout_x64']
deps = {{
    'src/third_party/llvm-build/Release+Asserts': {{
        'dep_type': 'gcs',
        'condition': 'host_os == "linux"',
        'bucket': 'chromium-browser-clang',
        'objects': [
            {{'object_name': {clang_obj!r}, 'sha256sum': {clang_sha!r}, 'size_bytes': {clang_size}, 'generation': 11}},
            {{'object_name': {rt_obj!r}, 'sha256sum': {rt_sha!r}, 'size_bytes': {rt_size}, 'generation': 12}},
            {{'object_name': {objdump_obj!r}, 'sha256sum': {objdump_sha!r}, 'size_bytes': {objdump_size}, 'generation': 16}},
        ],
    }},
    'src/third_party/rust-toolchain': {{
        'dep_type': 'gcs',
        'condition': 'host_os == "linux"',
        'bucket': 'chromium-browser-clang',
        'objects': [
            {{'object_name': {rust_obj!r}, 'sha256sum': {rust_sha!r}, 'size_bytes': {rust_size}, 'generation': 13}},
        ],
    }},
    'src/third_party/node/linux': {{
        'dep_type': 'gcs',
        'condition': 'checkout_linux',
        'bucket': 'chromium-nodejs',
        'objects': [
            {{'object_name': {node_obj!r}, 'sha256sum': {node_sha!r}, 'size_bytes': {node_size}, 'generation': 14}},
        ],
    }},
    'src/third_party/node/node_modules': {{
        'dep_type': 'gcs',
        'bucket': 'chromium-nodejs',
        'objects': [
            {{'object_name': {mod_obj!r}, 'sha256sum': {mod_sha!r}, 'size_bytes': {mod_size}, 'generation': 15,
              'output_file': 'node_modules.tar.gz'}},
        ],
    }},
    'src/buildtools/linux64-format': {{
        'dep_type': 'gcs',
        'condition': 'host_os == "linux"',
        'bucket': 'chromium-clang-format',
        'objects': [
            {{'object_name': 'cf-hash', 'sha256sum': {cf_sha!r}, 'size_bytes': {cf_size}, 'generation': 17,
              'output_file': 'clang-format'}},
        ],
    }},
    'src/third_party/subresource-filter-ruleset/data': {{
        'dep_type': 'gcs',
        'bucket': 'chromium-ruleset',
        'objects': [
            {{'object_name': 'ruleset-hash', 'sha256sum': {'9' * 64!r}, 'size_bytes': 99, 'generation': 18}},
        ],
    }},
    {sysroot['destination']!r}: {{
        'dep_type': 'gcs',
        'condition': 'checkout_linux and checkout_x64',
        'bucket': {sysroot['bucket']!r},
        'objects': [
            {{'object_name': {sysroot['objectName']!r}, 'sha256sum': {sys_sha!r}, 'size_bytes': {sys_size}, 'generation': {sysroot['generation']}}},
        ],
    }},
}}
"""
            ci.git(src, 'init', '-q')
            ci.git(src, 'config', 'user.name', 'Fixture')
            ci.git(src, 'config', 'user.email', 'fixture@example.invalid')
            (src / 'DEPS').write_text(deps_source)
            (src / 'buildtools/linux64-format').mkdir(parents=True)
            (src / 'buildtools/linux64-format/README.chromium').write_text('tracked format readme\n')
            (src / 'third_party/ninja').mkdir(parents=True)
            (src / 'third_party/ninja/README.chromium').write_text('tracked ninja readme\n')
            (src / 'third_party/subresource-filter-ruleset/data').mkdir(parents=True)
            (src / 'third_party/subresource-filter-ruleset/data/README').write_text('tracked ruleset readme\n')
            (src / '.gitmodules').write_text(
                '[submodule "third_party/fixture_dep"]\n\tpath = third_party/fixture_dep\n\turl = https://chromium.googlesource.com/dep.git\n')
            ci.git(
                src, 'add', 'DEPS', '.gitmodules', 'buildtools/linux64-format/README.chromium',
                'third_party/ninja/README.chromium', 'third_party/subresource-filter-ruleset/data/README')
            ci.git(src, 'update-index', '--add', '--cacheinfo', f'160000,{v8_rev},v8')
            ci.git(src, 'update-index', '--add', '--cacheinfo', f'160000,{dep_rev},third_party/fixture_dep')
            ci.git(src, 'commit', '-qm', 'chromium base')
            chromium_base = ci.git(src, 'rev-parse', 'HEAD')

            (site / '.gclient').write_text('solutions = [{"name": "src"}]\ntarget_os = ["android"]\n')
            for gen_rel in cipd.REQUIRED_GENERATED_FILES:
                target = site / gen_rel
                target.parent.mkdir(parents=True, exist_ok=True)
                if gen_rel == cipd.GCLIENT_ARGS:
                    target.write_text("# Generated from 'DEPS'\ncheckout_android = true\ncheckout_x64 = true")
                else:
                    target.write_text(f'generated {gen_rel}\n')
            sync_record_text = ci.android_sync_record(src, 'x64', chromium_base) + '\n'
            (src / '.git/aegis-android-sync-architecture').write_text(sync_record_text)
            self.assertEqual(ci.android_sync_architecture(src, chromium_base), 'x64')
            (site / '.aegis-android-sync-architecture').write_text(sync_record_text)

            (browser / 'ci-pins/android.json').write_text(json.dumps({
                'version': '158.0.8127.92', 'commit': chromium_base, 'patchDirectory': 'patches-android',
            }))
            ci.git(browser, 'add', '.')
            ci.git(browser, 'commit', '-qm', 'product commit')
            product_commit = ci.git(browser, 'rev-parse', 'HEAD')

            job = root / 'android-build-job'
            job.mkdir(mode=0o700)
            shutil.copy2(site / '.gclient', job / '.gclient')
            (job / '.gclient').chmod(0o600)
            shutil.copytree(src, job / 'src', symlinks=True)
            for path in [job / 'src', *sorted((job / 'src').rglob('*'))]:
                if not path.is_symlink():
                    path.chmod(0o700 if path.is_dir() or (path.stat().st_mode & 0o100) else 0o600)

            # Stage node_modules via donor output_file path (and other archives via donor .gcs-cache)
            donor_mod_dir = src / 'third_party/node/node_modules'
            donor_mod_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(archives / mod_sha, donor_mod_dir / 'node_modules.tar.gz')
            (archives / mod_sha).unlink()
            donor_cache = site / '.gcs-cache'
            donor_cache.mkdir()
            for digest in (clang_sha, rt_sha, objdump_sha, rust_sha, node_sha, cf_sha, sys_sha):
                shutil.copy2(archives / digest, donor_cache / digest)

            with (lock_file.open('rb') as lease,
                  patch.object(snapshots, 'LINUX_HOST_SYSROOT', sysroot),
                  patch.object(snapshots, 'read_package_pins', return_value={})):
                fcntl.flock(lease.fileno(), fcntl.LOCK_EX)
                admission = ci.admit_android_sync(
                    site, lock_fd=lease.fileno(), site_id='b' * 32, browser=browser, product_commit=product_commit)
                self.assertEqual(admission['gitDependencies'], {'src/third_party/fixture_dep': dep_rev})
                roles = {item['objectName']: item['role'] for item in admission['gcsObjects']}
                self.assertEqual(roles[clang_obj], 'clang')
                self.assertEqual(roles[rt_obj], 'clang-runtime')
                self.assertEqual(roles[objdump_obj], 'llvm-extra')
                self.assertEqual(roles['cf-hash'], 'clang-format')
                self.assertNotIn('src/third_party/subresource-filter-ruleset/data',
                                 {item['destination'] for item in admission['gcsObjects']})

                # Verify CIPD destination holding tracked README.chromium passes snapshot & CIPD inventory guards
                donor_ninja = src / 'third_party/ninja'
                (donor_ninja / 'ninja').write_bytes(b'#!/bin/sh\n')
                (donor_ninja / 'ninja').chmod(0o755)
                tracked_ninja = cipd._tracked_cipd_subdir_entries(
                    src, shutil.which('git'), chromium_base, 'src/third_party/ninja', donor_ninja)
                self.assertEqual(tracked_ninja, ({'README.chromium'}, set()))
                (donor_ninja / 'README.chromium').write_text('tampered donor readme\n')
                self.assertIsNone(cipd._tracked_cipd_subdir_entries(
                    src, shutil.which('git'), chromium_base, 'src/third_party/ninja', donor_ninja))
                (donor_ninja / 'README.chromium').write_text('tracked ninja readme\n')
                (donor_ninja / 'ninja').unlink()

                self.assertTrue(snapshots._destination_holds_only_tracked_source(job, 'src/third_party/ninja'))
                self.assertTrue(snapshots._destination_holds_only_tracked_source(job, 'src/buildtools/linux64-format'))
                staged_ninja = root / 'staged-ninja'
                staged_ninja.mkdir(mode=0o700)
                (staged_ninja / 'ninja').write_bytes(b'#!/bin/sh\n')
                (staged_ninja / 'ninja').chmod(0o700)
                snapshots._merge_staged_tool_directory(staged_ninja, job / 'src/third_party/ninja', reserve=0)
                self.assertTrue((job / 'src/third_party/ninja/ninja').is_file())
                self.assertTrue((job / 'src/third_party/ninja/README.chromium').is_file())

                private_stat = (job / 'src').stat()
                origin = {
                    'site': str(site),
                    'sourceDevice': admission['sourceDevice'],
                    'sourceInode': admission['sourceInode'],
                    'donorHead': admission['donorHead'],
                    'privateSourceDevice': private_stat.st_dev,
                    'privateSourceInode': private_stat.st_ino,
                    'syncAdmission': admission,
                    'buildProfile': 'apk',
                    'minimumFreeGiB': 0,
                }
                (job / 'origin.json').write_text(json.dumps(origin))
                (job / 'origin.json').chmod(0o600)

                dep_receipt = ci.verify_android_private_deps(
                    job, admission=admission, browser=browser, product_commit=product_commit)
                snapshots.validate_receipt_binding(dep_receipt, admission, snapshots.source_identity(job), job)
                snapshots.validate_dependency_digest(dep_receipt, admission)

                gcs_receipt = ci.verify_android_private_gcs(
                    job, admission=admission, browser=browser, product_commit=product_commit,
                    profile='apk', archives=None)
                snapshots.validate_gcs_receipt(gcs_receipt, admission, 'apk', job)
                sysroot_dir = job / sysroot['destination']
                self.assertTrue((sysroot_dir / '.clang-format').is_file())
                self.assertTrue((sysroot_dir / 'usr/include/stdio.h').samefile(sysroot_dir / 'usr/include/stdio_alias.h'))
                self.assertTrue((job / 'src/third_party/node/node_modules/pkg/index.js').is_file())
                self.assertTrue((job / 'src/third_party/llvm-build/Release+Asserts/bin/llvm-objdump').is_file())
                clang_format_bin = job / 'src/buildtools/linux64-format/clang-format'
                self.assertTrue(clang_format_bin.is_file())
                if ci.os.name != 'nt':
                    self.assertTrue(bool(clang_format_bin.stat().st_mode & 0o100))
                self.assertTrue((job / 'src/buildtools/linux64-format/README.chromium').is_file())

                # Re-running private deps check after GCS extraction still succeeds.
                ci.verify_android_private_deps(
                    job, admission=admission, browser=browser, product_commit=product_commit)

                # Redirect policy rejects HTTP downgrade and untrusted hosts.
                handler = ci._GcsHttpsRedirectHandler()
                req = ci.urllib.request.Request('https://storage.googleapis.com/bucket/obj')
                for bad_url in ('http://storage.googleapis.com/bucket/obj', 'https://evil.example/obj'):
                    with self.assertRaisesRegex(ValueError, 'Disallowed GCS redirect target'):
                        handler.redirect_request(req, None, 302, 'Found', {}, bad_url)
                redirected = handler.redirect_request(
                    req, None, 302, 'Found', {}, 'https://storage-download.googleusercontent.com/bucket/obj')
                self.assertIsNotNone(redirected)

                # Negative checks: untracked V8 file, tampered root DEPS, and tampered dependency file are rejected.
                evil_v8 = job / 'src/v8/evil.h'
                evil_v8.write_text('// untracked\n')
                with self.assertRaisesRegex(ValueError, 'Android source or Git dependencies differ'):
                    ci.verify_android_private_deps(
                        job, admission=admission, browser=browser, product_commit=product_commit)
                evil_v8.unlink()

                saved_deps = (job / 'src/DEPS').read_bytes()
                (job / 'src/DEPS').write_text('# tampered\n')
                with self.assertRaisesRegex(ValueError, 'differ from the pinned checkout|Android source'):
                    ci.verify_android_private_deps(
                        job, admission=admission, browser=browser, product_commit=product_commit)
                (job / 'src/DEPS').write_bytes(saved_deps)

                (job / 'src/third_party/fixture_dep/dep.txt').write_text('tampered\n')
                with self.assertRaisesRegex(ValueError, 'differ from the pinned checkout'):
                    ci.verify_android_private_deps(
                        job, admission=admission, browser=browser, product_commit=product_commit)


class RuntimeAcceptanceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.src = self.root / 'src'
        self.src.mkdir()
        self.artifact = self.root / 'candidate.zip'
        self.artifact.write_bytes(b'package fixture')
        self.result = {'runId': 'local-1', 'artifactSha256': ci.sha256(self.artifact)}
        self.baseline = {
            'productCommit': 'product', 'productVersion': '1.0.0.1',
            'sourceTree': 'chromium', 'v8Tree': 'v8', 'featureContractSha256': 'contract',
            'platform': 'mac-arm64',
        }
        self.features = {'features': [{'id': 'example', 'platforms': list(ci.RELEASE_PLATFORM.values())}]}
        self.receipt = {**self.baseline, **self.result, 'checks': dict.fromkeys(ci.REQUIRED_CHECKS, 'passed'),
                        'evidenceFiles': ['runtime.log']}
        self.command = [sys.executable, str(self.root / 'wrapper.py')]

    def invoke(self, **options):
        ci.write_json(self.root / 'feature-baseline.json', self.baseline)
        return ci.collect_runtime_receipt(self.command, self.artifact, self.src, self.src,
                                          self.root, 0, self.result, self.baseline, self.features, **options)

    def emit(self, argv, *_args, log_name='runtime.log', **_kwargs):
        directory = Path(argv[argv.index('--evidence') + 1])
        log = directory / log_name
        log.write_text('fixture executed')
        output = {**self.receipt, 'featureChecks': {'example': {
            'file': log.name, 'sha256': ci.sha256(log), 'status': 'passed', 'executed': 1}}}
        ci.write_json(Path(argv[argv.index('--receipt') + 1]), output)

    def test_fresh_evidence_and_preserved_raw_receipt_for_each_platform(self):
        for platform in ci.RELEASE_PLATFORM.values():
            with self.subTest(platform=platform), patch.object(ci, 'run', side_effect=self.emit):
                self.baseline['platform'] = platform
                summary = self.invoke()
                path = self.root / self.result['runtimeReceipt']['file']
                self.assertEqual(ci.sha256(path), self.result['runtimeReceipt']['sha256'])
                self.assertEqual(json.loads(path.read_text())['evidenceFiles'], ['runtime.log'])
                ci.contract.validate_features(summary, self.features, 'contract', platform, self.root)
                self.assertEqual(self.root / summary['evidenceFiles'][0], path.parent / 'runtime.log')
                ci.write_json(self.root / 'acceptance.json', summary)
        self.assertEqual(len(list(self.root.glob('acceptance-*/runtime/acceptance.json'))), 3)

    def test_result_and_summary_names_are_allowed_inside_runtime_evidence(self):
        for name in ('result.json', 'summary.md'):
            with self.subTest(name=name):
                self.receipt['evidenceFiles'] = [name]
                with patch.object(ci, 'run', side_effect=partial(self.emit, log_name=name)):
                    accepted = self.invoke()
                runtime = Path(self.result['runtimeReceipt']['file']).parent
                expected = (runtime / name).as_posix()
                self.assertEqual(accepted['evidenceFiles'], [expected])
                self.assertEqual(accepted['featureChecks']['example']['file'], expected)
                ci.contract.validate_features(accepted, self.features, 'contract', self.baseline['platform'], self.root)

    def test_runtime_acceptance_monitors_the_source_volume(self):
        with patch.object(ci, 'run', side_effect=self.emit) as run:
            self.invoke()
        _, cwd, log, disk, _ = run.call_args.args
        self.assertEqual(cwd, self.src)
        self.assertEqual(disk, self.src)
        self.assertEqual(log.parent.parent, self.root)

    def test_wrapper_exiting_success_without_receipt_preserves_previous_and_fails(self):
        # 以真正的空操作子进程重试相同 runId 和产物，不能读取顶层旧收据。
        with patch.object(ci, 'run', side_effect=self.emit):
            previous = self.invoke()
        ci.write_json(self.root / 'acceptance.json', previous)
        (self.root / 'wrapper.py').write_text('pass')
        with self.assertRaisesRegex(ValueError, '未生成收据'):
            self.invoke()
        self.assertFalse((self.root / 'acceptance.json').exists())
        archived, = self.root.glob('acceptance-*/previous-acceptance.json')
        self.assertEqual(json.loads(archived.read_text()), previous)

    def test_changed_baseline_after_runtime_is_rejected(self):
        def replace_input(argv, *args, **kwargs):
            self.emit(argv, *args, **kwargs)
            (self.root / 'feature-baseline.json').write_text('{}')

        with patch.object(ci, 'run', side_effect=replace_input):
            with self.assertRaisesRegex(ValueError, '功能基线发生变化'):
                self.invoke()

    def test_android_receipt_keeps_the_dependencies_digest_and_lab_environment(self):
        dependency_digest = '1' * 64
        self.baseline.update(platform='android-arm64', androidDependenciesSha256=dependency_digest)
        config = {'androidAdb': '/lab/adb'}
        lab_environment = {'ADB_SERVER_SOCKET': 'tcp:lab:5037'}
        with (patch.object(ci, 'run', side_effect=self.emit) as run,
              patch.object(ci, 'check_lab_adb', return_value=lab_environment) as adb):
            with self.assertRaisesRegex(ValueError, 'androidDependenciesSha256'):
                self.invoke(android_config=config, site_fd=8, supervisor='committed supervisor')
            self.receipt['androidDependenciesSha256'] = dependency_digest
            accepted = self.invoke(android_config=config, site_fd=8, supervisor='committed supervisor')
        adb.assert_called_with(config, self.root)
        self.assertEqual(run.call_args.kwargs, {
            'allow_path_lookup': False, 'site_fd': 8, 'supervisor': 'committed supervisor', 'env': lab_environment,
        })
        self.assertEqual(accepted['androidDependenciesSha256'], dependency_digest)

    def test_runtime_receipt_only_references_uploadable_logs_from_the_current_attempt(self):
        (self.root / 'result.json').write_text('workflow result')
        for relative, error in (('../../result.json', '可见的相对验收日志路径'),
                                ('.hidden.log', '可见的相对验收日志路径'),
                                ('acceptance.json', '收据不能作为本次验收日志')):
            with self.subTest(path=relative), patch.object(ci, 'run', side_effect=self.emit):
                self.receipt['evidenceFiles'] = [relative]
                with self.assertRaisesRegex(ValueError, error):
                    self.invoke()


if __name__ == '__main__':
    unittest.main()
