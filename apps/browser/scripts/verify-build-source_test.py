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
        self.git(self.src, 'add', 'v8')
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

    def prepare_android(self):
        (self.browser / 'ci-pins').mkdir()
        shutil.copytree(self.browser / 'patches', self.browser / 'patches-android')
        (self.browser / 'ci-pins/android.json').write_text(json.dumps({
            'commit': (self.browser / 'CHROMIUM_COMMIT').read_text(),
            'patchDirectory': 'patches-android',
        }))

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
        with self.assertRaisesRegex(ValueError, '补丁目录必须位于'):
            check.verify_source(self.src, self.browser, platform='android')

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
