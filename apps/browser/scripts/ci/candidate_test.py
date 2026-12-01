"""验证版本、补丁、平台隔离和产物验收约束。"""
import hashlib
import importlib.util
import inspect
import json
import os
import re
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import runpy
import signal
import socket
import threading
import time
from unittest.mock import ANY, patch

spec = importlib.util.spec_from_file_location('candidate', Path(__file__).with_name('candidate.py'))
ci = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ci)


class CandidateTests(unittest.TestCase):
    def setUp(self):
        environment = patch.dict(os.environ)
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop("CHROMIUM_ROOT", None)

    @unittest.skipUnless(sys.platform == 'linux', 'Linux checkout cancellation')
    def test_candidate_sigterm_during_verification_releases_only_its_own_lock(self):
        with tempfile.TemporaryDirectory() as directory:
            lock = Path(directory) / '.aegis-ci-lock'
            previous = signal.getsignal(signal.SIGTERM)
            with self.assertRaises(InterruptedError):
                with ci.candidate_checkout_lock(lock, True):
                    os.kill(os.getpid(), signal.SIGTERM)
            self.assertFalse(lock.exists())
            self.assertEqual(signal.getsignal(signal.SIGTERM), previous)
            lock.mkdir()
            with self.assertRaises(FileExistsError):
                with ci.candidate_checkout_lock(lock, True):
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
            self.assertEqual(json.loads(counter.read_text()), {'number': 2})
            self.assertFalse(counter.is_symlink())
            self.assertTrue(old_temp.is_symlink())
            self.assertEqual(sentinel.read_text(), 'preserve')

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

    def test_candidate_workflow_routes_to_supported_host_architectures(self):
        workflow = (ci.ROOT / '.github/workflows/chromium-candidate.yml').read_text()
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
        self.assertIn('if: ${{ inputs.android_native_x64 && '
                      '(inputs.windows_hosted_trial || inputs.windows_preflight_only) }}', workflow)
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
            self.assertEqual(log.read_text(), 'validated evidence')
            self.assertIn('Chromium 候选证据', (evidence / 'summary.md').read_text())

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
            self.assertEqual(ci.git('repo & data', 'rev-parse', 'HEAD^{tree}', env=environment), 'value')
        output.assert_called_once_with(
            [executable, '--no-replace-objects', '-C', 'repo & data', 'rev-parse', 'HEAD^{tree}'],
            env=environment, text=True, shell=False)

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
                result = json.loads((root / 'evidence/result.json').read_text())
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
            self.assertEqual(json.loads((root / 'evidence/result.json').read_text())['status'], 'failed')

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
                source, browser, evidence = root / 'src', root / 'browser', root / 'evidence'
                gn = source / 'buildtools/linux64/gn'
                ninja = source / 'third_party/ninja/ninja'
                output = source / 'out/AegisAndroidCandidate'
                gn.parent.mkdir(parents=True)
                ninja.parent.mkdir(parents=True)
                (source / 'BUILD.gn').touch()
                (source / 'v8').mkdir()
                (root / '.gclient').write_text('solutions = [{"name": "src"}]\ntarget_os = ["android"]\n')
                (root / '.aegis-android-sync-architecture').write_text(ci.android_sync_record(source, 'x64', '1' * 40))
                if drift == 'stale':
                    (output / 'apks').mkdir(parents=True)
                    (output / 'apks/ChromePublic.apk').write_bytes(b'previous APK')
                    (output / 'apks/ChromePublic.apk.idsig').write_bytes(b'previous signature')
                    (output / 'obj').mkdir()
                    (output / 'obj/browser.dex').write_bytes(b'previous intermediate')
                (browser / 'args').mkdir(parents=True)
                (browser / 'scripts').mkdir()
                supervisor_contents = (ci.BROWSER / 'scripts/build_processes.py').read_text()
                (browser / 'scripts/build_processes.py').write_text('raise SystemExit(99)')
                verifier = ci.BROWSER / 'scripts/android-build-profile.sh'
                verifier_contents = verifier.read_bytes()
                (browser / 'scripts' / verifier.name).write_text('echo changed-helper >&2; exit 99\n')
                (browser / 'args/aegis-android.gn').write_text('android_static_analysis = false\n')
                (source / 'internal.gni').write_text(
                    'aegis_android_internal_access_options = true\n'
                    'aegis_android_access_product_channel = "alpha"\n')
                effective = {
                    'aegis_android_internal_access_options': 'false' if compile_apk else 'true',
                    'aegis_android_access_product_channel': '"unknown"' if compile_apk else '"alpha"',
                    'android_channel': '"default"',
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
                    if args == ('show', f'{commit}:apps/browser/scripts/build_processes.py'):
                        return supervisor_contents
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
                      patch.object(ci, 'android_dependency_digest',
                                   side_effect=['before', 'after' if drift == 'dependencies' else 'before']),
                      patch.object(ci.shutil, 'disk_usage') as usage,
                      patch.object(ci, 'apply_if_base'), patch.object(ci, 'verify_tree', return_value='tree')):
                    usage.return_value.free = 200 * 1024**3
                    with self.assertRaisesRegex(RuntimeError if log else ValueError, re.escape(log or diagnostic)):
                        ci.build('android', evidence)

                validate_version.assert_called_once_with(source, browser, 0, enforce_history=True, android_args=template)
                self.assertEqual((evidence / 'gn-profile-input.gn').read_bytes(), template.encode())
                self.assertEqual((evidence / verifier.name).read_bytes(), verifier_contents)
                if (source / 'generated-args.gn').exists():
                    self.assertNotIn('android_static_analysis', (source / 'generated-args.gn').read_text())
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
                result = json.loads((evidence / 'result.json').read_text())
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
                    summary = (path / 'summary.md').read_text()
                    self.assertEqual(warning in summary, unassessed)
                    self.assertEqual('fixture-CVE' in summary, bool(security_fields.get('unresolvedExploited')))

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
        self.assertIn('cancel-in-progress: true', workflow)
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

    def test_candidate_workflow_is_manual_until_dedicated_runners_are_ready(self):
        workflow = (ci.ROOT / '.github/workflows/chromium-candidate.yml').read_text()
        trigger = workflow.split('permissions:', 1)[0]
        self.assertIn('workflow_dispatch:', trigger)
        self.assertNotIn('\n  push:', trigger)


if __name__ == '__main__':
    unittest.main()
