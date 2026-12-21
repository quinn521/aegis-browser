"""真实小型 Git 仓库验证源码门禁，不启动 Chromium 编译。"""
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess  # nosec B404 - 使用参数数组且不启用 shell。
import sys
import tempfile
import unittest
from unittest.mock import patch

from ci.candidate import candidate_checkout

spec = importlib.util.spec_from_file_location('verify_source', Path(__file__).with_name('verify-build-source.py'))
check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check)

_FAST_GIT_TEMP = None
_ORIGINAL_MODULE_PATH = None


def _resolve_darwin_native_git():
    try:
        found = subprocess.check_output(['xcrun', '--find', 'git'], text=True, stderr=subprocess.DEVNULL).strip()
        if found and Path(found).is_file() and os.access(found, os.X_OK):
            return found
    except (OSError, subprocess.SubprocessError):
        pass
    for candidate in ('/Applications/Xcode.app/Contents/Developer/usr/bin/git',
                      '/Library/Developer/CommandLineTools/usr/bin/git'):
        if Path(candidate).is_file() and os.access(candidate, os.X_OK):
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
    _ORIGINAL_MODULE_PATH = os.environ.get('PATH')
    os.environ['PATH'] = f'{bin_dir}{os.pathsep}{_ORIGINAL_MODULE_PATH}' if _ORIGINAL_MODULE_PATH else str(bin_dir)


def tearDownModule():
    global _FAST_GIT_TEMP, _ORIGINAL_MODULE_PATH
    if _ORIGINAL_MODULE_PATH is not None:
        os.environ['PATH'] = _ORIGINAL_MODULE_PATH
        _ORIGINAL_MODULE_PATH = None
    elif _FAST_GIT_TEMP is not None:
        os.environ.pop('PATH', None)
    if _FAST_GIT_TEMP is not None:
        _FAST_GIT_TEMP.cleanup()
        _FAST_GIT_TEMP = None


class SourceTests(unittest.TestCase):
    def test_private_verifier_cli_imports_in_a_clean_process(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            source = root / 'src'
            source.mkdir()
            context = root / 'context.json'
            context.write_text('{}')
            (root / 'origin.json').write_text('{"different": true}')
            environment = {name: os.environ[name] for name in ('PATH', 'TMPDIR', 'SYSTEMROOT') if name in os.environ}
            environment['PYTHONDONTWRITEBYTECODE'] = '1'
            for platform, expected in (
                    ('android', 'Private verification context differs from its build-owned record'),
                    ('desktop', 'Private Android context requires the Android verifier')):
                with self.subTest(platform=platform):
                    result = subprocess.run(
                        [sys.executable, '-B', str(Path(__file__).with_name('verify-build-source.py').resolve()),
                         '--source', str(source), '--platform', platform, '--private-context', str(context)],
                        cwd=root, env=environment, text=True, capture_output=True)
                    self.assertEqual(result.returncode, 1)
                    self.assertIn(expected, result.stderr)
                    self.assertNotIn('ModuleNotFoundError', result.stderr)
                    self.assertNotIn('No module named', result.stderr)
            if os.name == 'posix':
                # Matching context enters the real lease checker: a public job
                # directory must fail its ownership/mode gate in this process.
                (root / 'origin.json').write_text(context.read_text())
                root.chmod(0o755)
                result = subprocess.run(
                    [sys.executable, '-B', str(Path(__file__).with_name('verify-build-source.py').resolve()),
                     '--source', str(source), '--platform', 'android', '--private-context', str(context)],
                    cwd=root, env=environment, text=True, capture_output=True)
                self.assertEqual(result.returncode, 1)
                self.assertIn('Use a private job directory for tool snapshots', result.stderr)

    def setUp(self):
        environment = patch.dict(os.environ)
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop("CHROMIUM_ROOT", None)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name).resolve()
        self.src = root / 'src'
        self.browser = root / 'browser'
        self.src.mkdir()
        (self.browser / 'patches/v8').mkdir(parents=True)
        (self.browser / 'overlay').mkdir()
        self.init(self.src)
        v8 = self.src / 'v8'
        v8.mkdir()
        self.init(v8)
        (v8 / 'value').write_text('original\n')
        self.commit(v8, 'base')
        (self.src / 'DEPS').write_text("vars = {'ninja_version': 'fixture'}\n")
        self.git(self.src, 'add', 'v8', 'DEPS')
        (self.src / 'value').write_text('original\n')
        self.commit(self.src, 'base')
        (self.browser / 'CHROMIUM_COMMIT').write_text(self.git(self.src, 'rev-parse', 'HEAD'))
        for src, directory in [(self.src, self.browser / 'patches'), (v8, self.browser / 'patches/v8')]:
            (src / 'value').write_text('current\n')
            self.commit(src, 'patch')
            (directory / 'one.patch').write_text(self.git(src, 'format-patch', '-1', '--stdout') + '\n')
            (directory / 'series').write_text('one.patch\n')
        (self.browser / 'overlay/value').write_text('current\n')

    def git(self, src, *args):
        executable = shutil.which('git')
        if not executable:
            self.fail('Git 测试需要 git 可执行文件')
        # 已审计：固定工具或测试解释器的 argv；无 shell，无外部命令文本。
        # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit.dangerous-subprocess-use-audit
        return subprocess.check_output([executable, '-C', str(src), *args], text=True, stderr=subprocess.DEVNULL).strip()  # nosec B603

    def init(self, src):
        self.git(src, 'init', '-q')
        self.git(src, 'config', 'user.name', 'Fixture')
        self.git(src, 'config', 'user.email', 'fixture@example.invalid')

    def commit(self, src, message):
        self.git(src, 'add', 'value')
        self.git(src, 'commit', '-qm', message)

    def test_current_source_and_overlay_pass_without_build_claim(self):
        result = check.verify_source(self.src, self.browser)
        self.assertTrue(result['sourceVerified'])
        self.assertFalse(result['built'])
        self.assertFalse(result['runtimeTested'])

    def test_overlay_skips_python_cache_but_checks_sources(self):
        cache = self.browser / 'overlay/__pycache__'
        cache.mkdir()
        (cache / 'local.cpython-314.pyc').write_bytes(b'cache')
        self.assertEqual(check.verify_source(self.src, self.browser)['overlayFilesChecked'], 1)
        (cache / 'unexpected.py').write_text('pass\n')
        with self.assertRaisesRegex(ValueError, 'unexpected.py'):
            check.verify_source(self.src, self.browser)

    def prepare_android(self):
        (self.src.parent / '.gclient').write_text('solutions = [{"name": "src"}]\ntarget_os = ["android"]\n')
        from ci.candidate import android_sync_record
        self.chromium_pin = (self.browser / 'CHROMIUM_COMMIT').read_text().strip()
        (self.src.parent / '.aegis-android-sync-architecture').write_text(android_sync_record(self.src, 'x64', self.chromium_pin))
        self.init(self.browser)
        (self.browser / 'ci-pins').mkdir()
        (self.browser / 'config').mkdir()
        (self.browser / 'config/source-identity-excludes').touch()
        shutil.copytree(self.browser / 'patches', self.browser / 'patches-android')
        (self.browser / 'ci-pins/android.json').write_text(json.dumps({
            'commit': (self.browser / 'CHROMIUM_COMMIT').read_text(),
            'version': '158.0.8127.92',
            'patchDirectory': 'patches-android',
        }))
        self.git(self.browser, 'add', 'ci-pins', 'config', 'patches-android')
        self.git(self.browser, 'commit', '-qm', 'Commit Android inputs')

    def test_android_package_metadata_tracks_the_same_commit_as_gn_and_patches(self):
        self.prepare_android()
        args = self.browser / 'args'
        args.mkdir()
        metadata = args / 'android-delivery-version.json'
        patches = self.browser / 'patches-android'
        header = 'chrome/browser/ui/webui/help/aegis_github_update.h'
        (patches / 'series').write_text('0001-version.patch\n')
        (patches / '0001-version.patch').write_text(
            f'diff --git a/{header} b/{header}\nnew file mode 100644\n'
            f'--- /dev/null\n+++ b/{header}\n@@ -0,0 +1,2 @@\n'
            '+inline constexpr char kProductVersion[] = "12.0.0.451";\n'
            '+inline constexpr char kProductVersionLabel[] = "Ver 12.0 (451)";\n')
        for name, code in [('Ver 12.0 (451)', 2007000451), ('12.0.0.451', 2008000451)]:
            if name == '12.0.0.451':
                metadata.write_text(json.dumps({'productVersion': name}))
            (args / 'aegis-android.gn').write_text(
                f'android_override_version_name = "{name}"\nandroid_override_version_code = "{code}"\n')
            self.git(self.browser, 'add', 'args', 'patches-android')
            self.git(self.browser, 'commit', '-qm', 'Commit version inputs')
            commit = self.git(self.browser, 'rev-parse', 'HEAD')
            metadata.write_text('{"productVersion":"12.0.0.455"}')
            with self.assertRaisesRegex(ValueError, '产品版本来源不一致'):
                check.android_package_inputs(self.browser)
            pinned = check.android_package_inputs(self.browser, product_commit=commit)
            self.assertEqual((pinned['versionName'], pinned['versionCode']), (name, code))

    def test_android_uses_its_pin_and_complete_patch_tree(self):
        self.prepare_android()
        (self.browser / 'CHROMIUM_COMMIT').write_text('desktop-only-pin')
        (self.browser / 'overlay/value').write_text('desktop-only-layout\n')
        result = check.verify_source(self.src, self.browser, platform='android')
        self.assertTrue(result['sourceVerified'])
        self.assertEqual(result['platform'], 'android')
        self.assertEqual(result['patchDirectory'], 'patches-android')
        self.assertEqual(result['overlayFilesChecked'], 0)
        self.assertFalse(result['built'])

    def test_historical_product_pin_controls_gclient_tool_overrides(self):
        from ci.candidate import android_sync_record
        self.prepare_android()
        historical = self.git(self.browser, 'rev-parse', 'HEAD')
        config = self.src.parent / '.gclient'
        config.write_text('solutions = [{"name": "src", "custom_vars": {"ninja_version": "fixture"}}]\n'
                          'target_os = ["android"]\n')
        marker = self.src.parent / '.aegis-android-sync-architecture'
        marker.write_text(android_sync_record(self.src, 'x64', self.chromium_pin))
        pin_file = self.browser / 'ci-pins/android.json'
        pin_file.write_text(json.dumps(dict(json.loads(pin_file.read_text()), commit='1' * 40)))
        self.git(self.browser, 'commit', '-qam', 'Roll the product pin')
        result = check.verify_source(self.src, self.browser, platform='android', product_commit=historical)
        self.assertEqual(result['chromiumBase'], self.chromium_pin)
        self.assertTrue(result['dependenciesSha256'])

    def test_android_rejects_unrelated_source_and_preserves_it(self):
        self.prepare_android()
        (self.src / 'value').write_text('unrelated Android source\n')
        self.commit(self.src, 'unrelated')
        with self.assertRaisesRegex(ValueError, '源码与本次候选补丁不一致'):
            check.verify_source(self.src, self.browser, platform='android')
        self.assertEqual((self.src / 'value').read_text(), 'unrelated Android source\n')

    def test_android_rejects_hidden_worktree_changes_in_chromium_and_v8(self):
        self.prepare_android()
        for repo in (self.src, self.src / 'v8'):
            for flag in ('skip-worktree', 'assume-unchanged'):
                with self.subTest(repo=repo, flag=flag):
                    self.git(repo, 'update-index', '--' + flag, '--', 'value')
                    (repo / 'value').write_text('local edit\n')
                    self.assertEqual(self.git(repo, 'status', '--porcelain', '--ignore-submodules=all'), '')
                    with self.assertRaisesRegex(ValueError, 'source index'):
                        check.verify_source(self.src, self.browser, platform='android')
                    with (self.assertRaisesRegex(ValueError, 'source index'),
                          candidate_checkout(self.src.parent / '.aegis-ci-lock', True, source=self.src)):
                        self.fail('candidate admitted a hidden index entry before patch application')
                    self.assertEqual((repo / 'value').read_text(), 'local edit\n')
                    self.git(repo, 'update-index', '--no-' + flag, '--', 'value')
                    self.git(repo, 'restore', '--', 'value')

    def test_android_rejects_wrong_v8(self):
        self.prepare_android()
        (self.src / 'v8/value').write_text('unrelated V8 source\n')
        self.commit(self.src / 'v8', 'unrelated')
        with self.assertRaisesRegex(ValueError, '源码与本次候选补丁不一致'):
            check.verify_source(self.src, self.browser, platform='android')

    def test_android_rejects_patch_directory_outside_browser(self):
        self.prepare_android()
        (self.browser / 'ci-pins/android.json').write_text(json.dumps({
            'commit': (self.browser / 'CHROMIUM_COMMIT').read_text(),
            'patchDirectory': '../src',
        }))
        self.git(self.browser, 'commit', '-qam', 'Invalid Android patch path')
        with self.assertRaisesRegex(ValueError, '补丁目录必须位于'):
            check.verify_source(self.src, self.browser, platform='android')

    def test_android_uses_committed_pin_and_patches_despite_hidden_worktree_edits(self):
        self.prepare_android()
        paths = ['ci-pins/android.json', 'patches-android/one.patch', 'patches-android/v8/series']
        self.git(self.browser, 'update-index', '--skip-worktree', *paths)
        for path in paths:
            (self.browser / path).write_text('hidden local input\n')
        result = check.verify_source(self.src, self.browser, platform='android')
        self.assertEqual(result['chromiumVersion'], '158.0.8127.92')
        self.assertEqual(result['productCommit'], self.git(self.browser, 'rev-parse', 'HEAD'))
        for path in paths:
            self.assertEqual((self.browser / path).read_text(), 'hidden local input\n')

    def test_android_reuses_replay_baseline_and_still_rejects_checkout_drift(self):
        self.prepare_android()
        baseline = check.verify_source(self.src, self.browser, platform='android')
        with patch.object(check, 'verify_tree', side_effect=AssertionError('unexpected second replay')):
            self.assertEqual(check.verify_source(self.src, self.browser, platform='android', source_baseline=baseline),
                             {**baseline, 'sourceVerified': False, 'sourceMatchesBaseline': True})
            self.git(self.src / 'v8', 'commit', '--allow-empty', '-qm', 'Different checkout head')
            with self.assertRaisesRegex(ValueError, '源码与本次重放基线不一致'):
                check.verify_source(self.src, self.browser, platform='android', source_baseline=baseline)

    def test_android_relabelled_baseline_cannot_certify_changed_patch_series(self):
        self.prepare_android()
        baseline = check.verify_source(self.src, self.browser, platform='android')
        patch_file = self.browser / 'patches-android/one.patch'
        patch_file.write_text(patch_file.read_text().replace('\n+current\n', '\n+alternate\n'))
        self.git(self.browser, 'add', 'patches-android/one.patch')
        self.git(self.browser, 'commit', '-qm', 'Different Android patch series')
        baseline['productCommit'] = self.git(self.browser, 'rev-parse', 'HEAD')
        compared = check.verify_source(self.src, self.browser, platform='android', source_baseline=baseline)
        self.assertTrue(compared['sourceMatchesBaseline'])
        self.assertFalse(compared['sourceVerified'])
        with self.assertRaisesRegex(ValueError, '源码与本次候选补丁不一致'):
            check.verify_source(self.src, self.browser, platform='android')

    def test_android_uses_committed_ignore_rules_when_rechecking_dependencies(self):
        self.prepare_android()
        baseline = check.verify_source(self.src, self.browser, platform='android')
        excludes = 'config/source-identity-excludes'
        self.git(self.browser, 'update-index', '--skip-worktree', excludes)
        (self.browser / excludes).write_text('hidden-build-input\n')
        (self.src / 'v8/hidden-build-input').write_text('untracked\n')
        with self.assertRaisesRegex(ValueError, 'Android source or Git dependencies differ'):
            check.verify_source(self.src, self.browser, platform='android', source_baseline=baseline)

    def test_android_source_uses_recorded_sync_architecture_independent_of_producer_host(self):
        self.prepare_android()
        producer = ('linux', 'arm64')
        native_path = self.src.parent / '.aegis-android-sync-architecture'
        qemu = check.verify_source(self.src, self.browser, platform='android', producer_host=producer)
        self.assertEqual(qemu['syncHostCpu'], 'x64')
        native_path.write_text('aarch64\n')
        self.assertEqual(qemu['producerHost'], {'platform': 'linux', 'architecture': 'arm64'})
        with self.assertRaisesRegex(ValueError, 'Android builds require an x64 gclient sync record'):
            check.verify_source(self.src, self.browser, platform='android', producer_host=producer, source_baseline=qemu)

    def test_android_source_rejects_edited_sync_selectors_and_alternate_deps(self):
        self.prepare_android()
        config = self.src.parent / '.gclient'
        for overrides, diagnostic in (
                ('"custom_vars": {"non_git_source": False}', 'requires host_cpu=x64'),
                ('"deps_file": "CUSTOM_DEPS"', 'requires the default Chromium DEPS')):
            with self.subTest(overrides=overrides):
                config.write_text(f'solutions = [{{"name": "src", {overrides}}}]\n'
                                  'target_os = ["android"]\n')
                with self.assertRaisesRegex(ValueError, diagnostic):
                    check.verify_source(self.src, self.browser, platform='android')

    def test_sibling_checkout_cannot_inherit_android_sync_record(self):
        self.prepare_android()
        sibling = self.src.with_name('src-old')
        shutil.copytree(self.src, sibling)
        with self.assertRaisesRegex(ValueError, 'different checkout'):
            check.verify_source(sibling, self.browser, platform='android')

    def test_replaced_canonical_checkout_cannot_inherit_bound_record(self):
        self.prepare_android()
        from ci.candidate import android_sync_record
        marker = self.src.parent / '.aegis-android-sync-architecture'
        for legacy in ('x64', 'x86_64', 'v2 x64 123:456'):
            marker.write_text(legacy)
            with self.assertRaisesRegex(ValueError, '--android-sync once'):
                check.android_sync_architecture(self.src, self.chromium_pin)
        marker.write_text('v3 x64')
        with self.assertRaisesRegex(ValueError, 'incomplete'):
            check.android_sync_architecture(self.src, self.chromium_pin)
        marker.write_text(android_sync_record(self.src, 'x64', self.chromium_pin))
        old = self.src.with_name('old')
        self.src.rename(old)
        self.src.mkdir()
        with self.assertRaisesRegex(ValueError, 'different checkout'):
            check.android_sync_architecture(self.src, self.chromium_pin)

    def test_pin_roll_requires_a_new_sync_even_for_the_same_checkout_and_selection(self):
        self.prepare_android()
        pin_file = self.browser / 'ci-pins/android.json'
        rolled = dict(json.loads(pin_file.read_text()), commit='1' * 40)
        self.assertNotEqual(rolled['commit'], self.chromium_pin)
        pin_file.write_text(json.dumps(rolled))
        self.git(self.browser, 'commit', '-qam', 'Roll Android pin')
        with self.assertRaisesRegex(ValueError, 'Chromium pin'):
            check.verify_source(self.src, self.browser, platform='android')

    def test_android_requires_a_sync_architecture_record(self):
        self.prepare_android()
        (self.src.parent / '.aegis-android-sync-architecture').unlink()
        with self.assertRaisesRegex(ValueError, 'Android sync architecture is unrecorded'):
            check.verify_source(self.src, self.browser, platform='android')

    def test_android_untracked_ignore_file_cannot_hide_itself_and_source(self):
        self.prepare_android()
        v8 = self.src / 'v8'
        hidden = v8 / 'local'
        hidden.mkdir()
        (hidden / '.gitignore').write_text('.gitignore\n*.h\n')
        (hidden / 'header.h').write_text('// hidden build input\n')
        self.assertEqual(self.git(v8, 'status', '--porcelain'), '')
        with self.assertRaisesRegex(ValueError, 'Untracked Android ignore rule can hide build inputs'):
            check.verify_source(self.src, self.browser, platform='android')

    def test_android_rejects_source_excluded_only_by_local_git_repository(self):
        self.prepare_android()
        baseline = check.verify_source(self.src, self.browser, platform='android')
        v8 = self.src / 'v8'
        (v8 / '.git/info/exclude').write_text('hidden-build-input\n')
        (v8 / 'hidden-build-input').write_text('untracked\n')
        self.assertEqual(self.git(v8, 'status', '--porcelain'), '')
        with self.assertRaisesRegex(ValueError, 'Android source or Git dependencies differ'):
            check.verify_source(self.src, self.browser, platform='android', source_baseline=baseline)

    def test_unsaved_work_is_preserved(self):
        (self.src / 'value').write_text('do not overwrite\n')
        with self.assertRaisesRegex(ValueError, '未保存'):
            check.verify_source(self.src, self.browser)
        self.assertEqual((self.src / 'value').read_text(), 'do not overwrite\n')

    def test_stale_committed_tree_is_rejected(self):
        (self.src / 'value').write_text('old source\n')
        self.commit(self.src, 'unrelated')
        with self.assertRaisesRegex(ValueError, '源码与本次候选补丁不一致'):
            check.verify_source(self.src, self.browser)

    def test_wrong_v8_is_rejected(self):
        (self.src / 'v8/value').write_text('old v8\n')
        self.commit(self.src / 'v8', 'unrelated')
        with self.assertRaises(ValueError):
            check.verify_source(self.src, self.browser)

    def test_copied_v8_without_git_cannot_borrow_parent_identity(self):
        (self.src / 'v8/.git').rename(Path(self.temp.name) / 'saved-v8-git')
        with self.assertRaisesRegex(ValueError, '独立 Git 来源'):
            check.verify_source(self.src, self.browser)

    def test_overlay_mismatch_and_missing_file_are_rejected(self):
        (self.browser / 'overlay/value').write_text('unpublished\n')
        with self.assertRaisesRegex(ValueError, 'overlay'):
            check.verify_source(self.src, self.browser)
        (self.browser / 'overlay/value').unlink()
        (self.browser / 'overlay/missing').write_text('missing\n')
        with self.assertRaisesRegex(ValueError, 'overlay'):
            check.verify_source(self.src, self.browser)


if __name__ == '__main__':
    unittest.main()
