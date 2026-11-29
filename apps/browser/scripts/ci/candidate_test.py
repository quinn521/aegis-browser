"""验证版本、补丁、平台隔离和产物验收约束。"""
import importlib.util
import inspect
import json
import re
from pathlib import Path
import subprocess
import tempfile
import unittest
import runpy
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('candidate', Path(__file__).with_name('candidate.py'))
ci = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ci)


class CandidateTests(unittest.TestCase):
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
        label_architectures = {'X64': {'amd64', 'x86_64'},
                               'ARM64': {'arm64', 'aarch64'}}
        for platform, labels in routes.items():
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
            self.assertEqual(ci.git('repo & data', 'rev-parse', 'HEAD^{tree}', env=environment), 'value')
        output.assert_called_once_with(
            [executable, '-C', 'repo & data', 'rev-parse', 'HEAD^{tree}'],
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
    def test_android_candidate_rejects_symlinked_output_roots(self):
        for link_output_root in (True, False):
            with self.subTest(link_output_root=link_output_root), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                output = root / 'src/out/AegisAndroidCandidate'
                link = output.parent if link_output_root else output
                link.parent.mkdir(parents=True)
                target = root / 'existing'
                target.mkdir()
                link.symlink_to(target, target_is_directory=True)
                with self.assertRaisesRegex(ValueError, re.escape(str(link))):
                    ci.require_android_candidate_paths(output)
                self.assertEqual(list(target.iterdir()), [])

    def test_android_tool_digest_tracks_installed_compiler_bytes(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory)
            for relative in ('third_party/r8/cipd/lib/r8.jar', 'third_party/typescript/linux-amd64/src/bin/tsc'):
                with self.subTest(relative=relative):
                    compiler = source / relative
                    compiler.parent.mkdir(parents=True)
                    compiler.write_bytes(b'original compiler')
                    original = ci.android_tools_digest(source)
                    compiler.write_bytes(b'modified compiler')
                    self.assertNotEqual(ci.android_tools_digest(source), original)

    @unittest.skipIf(ci.os.name == 'nt', 'Android 构建机使用 Linux 工具')
    def test_android_tool_digest_follows_linked_packages_and_rejects_cycles(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory)
            modules = source / 'third_party/node/node_modules'
            modules.mkdir(parents=True)
            package = source / 'installed-package'
            package.mkdir()
            (modules / 'fixture').symlink_to(package, target_is_directory=True)
            script = package / 'compile.js'
            script.write_text('first')
            original = ci.android_tools_digest(source)
            script.write_text('second')
            self.assertNotEqual(ci.android_tools_digest(source), original)
            (package / 'cyclic').symlink_to(package, target_is_directory=True)
            with self.assertRaisesRegex(ValueError, 'directory link loops'):
                ci.android_tools_digest(source)

    @unittest.skipIf(ci.os.name == 'nt', 'Android 构建机使用 Linux 工具')
    def test_android_tool_digest_rejects_external_tool_links(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / 'source'
            external = root / 'outside'
            external.write_bytes(b'host tool')
            gperf = source / 'third_party/gperf/cipd/bin/gperf'
            gperf.parent.mkdir(parents=True)
            gperf.symlink_to(external)
            with patch.object(ci, 'system_tool', return_value=str(external.resolve())):
                self.assertEqual(len(ci.android_tools_digest(source)), 64)
                gn = source / 'buildtools/linux64/gn'
                gn.parent.mkdir(parents=True)
                gn.symlink_to(external)
                with self.assertRaisesRegex(ValueError, 'tool file link escapes the checkout'):
                    ci.android_tools_digest(source)

    def test_android_native_trial_rejects_mismatched_host_before_source_access(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / 'config.json'
            config.write_text(json.dumps({'sourceRoot': str(root / 'missing')}))
            commit = '1' * 40
            with (patch.dict(ci.os.environ, {'AEGIS_CI_CONFIG': str(config), 'GITHUB_SHA': commit,
                                             'AEGIS_ANDROID_CANDIDATE_HOST_ARCH': 'x86_64'}),
                  patch.object(ci, 'product_status', return_value=''), patch.object(ci, 'git', return_value=commit),
                  patch.object(ci.contract, 'load', return_value=({'features': []}, 'contract')),
                  patch.object(ci.platform, 'machine', return_value='aarch64')):
                with self.assertRaisesRegex(ValueError, 'host architecture is aarch64, expected x86_64'):
                    ci.build('android', root / 'evidence')
            result = json.loads((root / 'evidence/result.json').read_text())
            self.assertEqual((result['status'], result['hostArchitecture'], result['expectedHostArchitecture']),
                             ('failed', 'aarch64', 'x86_64'))

    def test_android_candidate_requires_a_real_apk_in_its_run_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            default_apk = root / 'AegisAndroid/apks/ChromePublic.apk'
            default_apk.parent.mkdir(parents=True)
            default_apk.write_bytes(b'packageable default apk')
            default_receipt = default_apk.parent.parent / '.aegis-default-apk.json'
            default_receipt.write_text('default receipt')
            output = root / ci.PLATFORMS['android'][-1] / 'run'
            apk = output / 'apks/ChromePublic.apk'
            apk.parent.mkdir(parents=True)
            with self.assertRaisesRegex(ValueError, 'did not produce a real APK'):
                ci.require_android_candidate_apk(output)
            apk.write_bytes(b'fresh default apk')
            signature = apk.with_suffix('.apk.idsig')
            signature.write_bytes(b'fresh signature')
            ci.require_android_candidate_apk(output)
            self.assertEqual(default_apk.read_bytes(), b'packageable default apk')
            self.assertEqual(default_receipt.read_text(), 'default receipt')

    @unittest.skipIf(ci.os.name == 'nt', 'Android 候选使用 Linux 工具')
    def test_android_candidate_rejects_unsupported_profiles_and_build_time_drift(self):
        cases = (
            ('aarch64', 'import("//internal.gni")\n', 'gn-profile.log', 'aegis_android_internal_access_options = false'),
            ('x86_64', 'aegis_android_internal_access_options = false\n', 'gn-profile-template.log',
             'Android 基础参数不得开启内部 Access Options'),
            ('x86_64', 'android_channel = "default"\n', 'build.log', 'GN arguments changed during compilation'),
        )
        for host_arch, template, log, diagnostic in cases:
            with self.subTest(host=host_arch, log=log), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                ninja_changes_args = log == 'build.log'
                source, browser, evidence = root / 'source', root / 'browser', root / 'evidence'
                gn = source / 'buildtools/linux64/gn'
                ninja = source / 'third_party/ninja/ninja'
                gn.parent.mkdir(parents=True)
                ninja.parent.mkdir(parents=True)
                (source / 'BUILD.gn').touch()
                (root / '.gclient').touch()
                (browser / 'args').mkdir(parents=True)
                (browser / 'scripts').mkdir()
                verifier = ci.BROWSER / 'scripts/android-build-profile.sh'
                (browser / 'scripts' / verifier.name).write_bytes(verifier.read_bytes())
                (browser / 'args/aegis-android.gn').write_text(template)
                (source / 'internal.gni').write_text(
                    'aegis_android_internal_access_options = true\n'
                    'aegis_android_access_product_channel = "alpha"\n')
                effective = {'aegis_android_internal_access_options': 'false',
                             'aegis_android_access_product_channel': '"unknown"',
                             'android_channel': '"default"',
                             'chrome_public_manifest_package': '"com.gcsa.aegis"', 'host_cpu': '"x64"'}
                if log == 'gn-profile.log':
                    effective.update(aegis_android_internal_access_options='true',
                                     aegis_android_access_product_channel='"alpha"')
                ci.write_json(source / 'effective-args.json', [
                    {'name': name, 'default': {'value': value}} for name, value in effective.items()])
                gn.write_text('#!/bin/sh\n'
                              '[ "$PYTHONDONTWRITEBYTECODE" = 1 ] || exit 22\n'
                              'if [ "$1" = gen ]; then cp "$2/args.gn" generated-args.gn; exit $?; fi\n'
                              '[ "$1" = args ] && [ "$3" = --list ] && [ "$4" = --short ] &&\n'
                              '[ "$5" = --json ] && [ "$6" = -q ] &&\n'
                              'cat effective-args.json\n')
                ninja.write_text('#!/bin/sh\nset -eu\ntest "$PYTHONDONTWRITEBYTECODE" = 1\ntouch ninja-invoked\n'
                                 'mkdir -p "$2/apks"\nprintf APK > "$2/apks/ChromePublic.apk"\n'
                                 'printf idsig > "$2/apks/ChromePublic.apk.idsig"\n'
                                 'if [ "${TEST_CHANGE_SOURCE_COMMIT:-0}" = 1 ]; then touch source-head-changed;\n'
                                 'else printf "\\n# changed during compilation\\n" >> "$2/args.gn"; fi\n')
                for tool in (gn, ninja):
                    tool.chmod(0o755)
                (evidence / 'upstream').mkdir(parents=True)
                (evidence / 'upstream/latest.json').write_text('{}')
                config = root / 'config.json'
                config.write_text(json.dumps({'sourceRoot': str(source)}))
                legacy_counter = source / 'out/AegisAndroid/.aegis-ci/build-number.json'
                ci.write_json(legacy_counter, {'number': 9})
                current_counter = source / 'out/AegisAndroidCandidate/.aegis-ci/build-number.json'
                ci.write_json(current_counter, {'number': 5 if host_arch == 'aarch64' else 12})
                commit = '1' * 40
                pin = {'commit': commit, 'version': '158.0.8127.92'}
                runner_arch = 'ARM64' if host_arch == 'aarch64' else 'X64'

                def fixture_git(checkout, *args):
                    if args == ('rev-parse', 'HEAD', 'HEAD^{tree}'):
                        current = '2' * 40 if (checkout / 'source-head-changed').exists() else commit
                        return current + '\ntree'
                    return commit

                with (patch.dict(ci.os.environ, {'AEGIS_CI_CONFIG': str(config), 'GITHUB_SHA': commit,
                                                 'RUNNER_NAME': 'test-android', 'RUNNER_ARCH': runner_arch,
                                                 'AEGIS_ANDROID_CANDIDATE_HOST_ARCH': host_arch}),
                      patch.object(ci, 'BROWSER', browser), patch.object(ci, 'product_status', return_value=''),
                      patch.object(ci, 'git', side_effect=fixture_git),
                      patch.object(ci.contract, 'load', return_value=({'features': []}, 'contract')),
                      patch.object(ci.contract, 'validate_version', return_value=('2.0.0.13', 13)) as validate_version,
                      patch.object(ci.platform, 'system', return_value='Linux'),
                      patch.object(ci.platform, 'machine', return_value=host_arch),
                      patch.object(ci, 'candidate_pin', return_value=(pin, browser / 'patches')),
                      patch.object(ci.shutil, 'disk_usage') as usage,
                      patch.object(ci, 'apply_if_base'), patch.object(ci, 'verify_tree', return_value='tree'),
                      patch.object(ci, 'android_dependency_digest', return_value='dependencies')):
                    usage.return_value.free = 200 * 1024**3
                    with self.assertRaisesRegex(ValueError if ninja_changes_args else RuntimeError,
                                                re.escape(diagnostic if ninja_changes_args else log)):
                        ci.build('android', evidence)
                    validate_version.assert_called_once_with(source.resolve(), browser,
                                                            9 if host_arch == 'aarch64' else 12,
                                                            enforce_history=True)
                    if ninja_changes_args:
                        first = json.loads((evidence / 'result.json').read_text())['outputDirectory']
                        validate_version.return_value = ('2.0.0.14', 14)
                        with (patch.dict(ci.os.environ, {'TEST_CHANGE_SOURCE_COMMIT': '1'}),
                              self.assertRaisesRegex(ValueError, 'source commit or tree changed during compilation')):
                            ci.build('android', evidence)
                        second = json.loads((evidence / 'result.json').read_text())['outputDirectory']
                        self.assertNotEqual(first, second)
                        validate_version.assert_called_with(source.resolve(), browser, 13, enforce_history=True)

                self.assertEqual(json.loads(legacy_counter.read_text())['number'], 9)
                counter = 14 if ninja_changes_args else 5 if host_arch == 'aarch64' else 12
                self.assertEqual(json.loads(current_counter.read_text())['number'], counter)
                self.assertEqual((source / 'ninja-invoked').exists(), ninja_changes_args)
                self.assertFalse((evidence / 'candidate.apk').exists())
                for name in ('ChromePublic.apk', 'ChromePublic.apk.idsig'):
                    self.assertEqual(len(list(current_counter.parents[1].glob(f'*/apks/{name}'))),
                                     2 if ninja_changes_args else 0)
                self.assertEqual(len(list(current_counter.parents[1].glob('*/args.gn'))),
                                 2 if ninja_changes_args else int(log == 'gn-profile.log'))
                if not ninja_changes_args:
                    self.assertIn(diagnostic, (evidence / log).read_text())
                self.assertEqual((evidence / 'gn.log').exists(), log != 'gn-profile-template.log')
                if host_arch == 'aarch64':
                    self.assertIn('host_cpu = "x64"', (source / 'generated-args.gn').read_text().splitlines())
                result = json.loads((evidence / 'result.json').read_text())
                self.assertEqual(result['status'], 'failed')
                self.assertEqual(result['hostArchitecture'], host_arch)
                self.assertEqual(result['runnerArchitecture'], runner_arch)
                self.assertEqual(result['runnerName'], 'test-android')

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
