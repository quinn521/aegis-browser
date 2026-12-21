"""Offline tests for CIPD registration, archive identity and installed payload bytes."""
import ast
import base64
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import signal
import stat
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from types import SimpleNamespace
import zipfile

import android_build_snapshot as snapshots
import android_cipd as cipd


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


@unittest.skipUnless(os.name == 'posix', 'Android transition requires POSIX ownership and flock')
class LegacyAndroidSiteTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.site = self.checkout('delivery-site')
        self.source = self.site / 'src'
        self.output = self.source / 'out/AegisAndroid'
        self.lock = self.site / '.aegis-cipd.lock'

    def checkout(self, name):
        site = self.root / name
        site.mkdir(mode=0o755)
        (site / 'src').mkdir(mode=0o755)
        (site / 'src/BUILD.gn').touch()
        (site / '.gclient').write_text("target_os = ['android']\n")
        return site

    def make_output(self):
        self.output.parent.mkdir(mode=0o755)
        self.output.mkdir(mode=0o755)

    def other_owner(self, target):
        original = Path.lstat

        def metadata(path):
            entry = original(path)
            if path == target:
                values = list(entry)
                values[4] = os.geteuid() + 1
                return os.stat_result(values)
            return entry

        return patch.object(Path, 'lstat', autospec=True, side_effect=metadata)

    def test_entry_configurations_admit_their_own_sites(self):
        candidate = self.checkout('candidate-site')
        config = self.root / 'candidate.json'
        config.write_text(json.dumps({'sourceRoot': str(candidate / 'src')}))
        config.chmod(0o644)
        candidate_identity = cipd.read_android_site_config(config, candidate=True)
        delivery_identity = cipd.android_site_identity(self.site)
        marker = self.root / '.chromium-root'
        marker.write_text(f'{self.site}\n')
        marker.chmod(0o644)
        self.assertEqual(cipd.read_android_site_config(marker), delivery_identity)

        for site, admitted, different in ((self.site, delivery_identity, candidate_identity),
                                          (candidate, candidate_identity, delivery_identity)):
            with self.subTest(site=site), cipd.chromium_site_lock(site, exclusive=True, inspect_git=False) as fd:
                self.assertFalse(cipd.android_build_uses_private_inputs(site, site / 'src', descriptor=fd,
                                                                       expected_identity=admitted))
                # Local output selection can use either checkout independently.
                self.assertFalse(cipd.android_build_uses_private_inputs(site, site / 'src', descriptor=fd))
                with self.assertRaisesRegex(ValueError, 'differs from the configured site'):
                    cipd.android_build_uses_private_inputs(site, site / 'src', descriptor=fd,
                                                          expected_identity=different)

    def test_untrusted_config_cannot_authorize_a_checkout(self):
        config = self.root / 'candidate.json'
        config.write_text(json.dumps({'sourceRoot': str(self.source)}))
        config.chmod(0o664)
        with self.assertRaisesRegex(ValueError, 'protected root- or builder-owned'):
            cipd.read_android_site_config(config, candidate=True)
        config.chmod(0o644)
        with self.other_owner(config), self.assertRaisesRegex(ValueError, 'protected root- or builder-owned'):
            cipd.read_android_site_config(config, candidate=True)
        link = self.root / 'redirect.json'
        link.symlink_to(config)
        with self.assertRaisesRegex(ValueError, 'protected root- or builder-owned'):
            cipd.read_android_site_config(link, candidate=True)
        self.root.chmod(0o777)
        with self.assertRaisesRegex(ValueError, 'Untrusted tool snapshot directory'):
            cipd.read_android_site_config(config, candidate=True)

    def test_first_shared_lock_checks_identity_and_permissions(self):
        import fcntl

        identity = cipd.android_site_identity(self.site)
        other = self.checkout('other-site')
        with self.assertRaisesRegex(ValueError, 'differs from the configured site'):
            cipd.open_legacy_android_site_lock(other, other / 'src', expected_identity=identity)
        self.assertFalse((other / self.lock.name).exists())
        for path in (self.site, self.source):
            with self.other_owner(path), self.assertRaisesRegex(ValueError, 'ownership|registration'):
                cipd.open_legacy_android_site_lock(self.site, self.source, expected_identity=identity)
            self.assertFalse(self.lock.exists())
        with self.assertRaisesRegex(ValueError, 'independently configured'):
            cipd.open_legacy_android_site_lock(self.site, self.source, expected_identity=None)
        self.assertFalse(self.lock.exists())

        # Retain the older same-account producer's coordination directory.
        (self.site / (cipd.COORDINATION_PREFIX + 'a' * 32)).mkdir(mode=0o700)
        umask = os.umask(0)
        try:
            descriptor = cipd.open_legacy_android_site_lock(self.site, self.source, expected_identity=identity)
        finally:
            os.umask(umask)
        with os.fdopen(descriptor, 'rb') as lock:
            fd = lock.fileno()
            self.assertEqual(stat.S_IMODE(os.fstat(fd).st_mode), 0o644)
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            self.assertFalse(cipd.android_build_uses_private_inputs(self.site, self.source, descriptor=fd,
                                                                   expected_identity=identity))
            with self.lock.open('rb') as competing, self.assertRaises(BlockingIOError):
                fcntl.flock(competing, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_existing_writable_legacy_lock_is_rejected_without_changing_it(self):
        self.lock.write_bytes(b'existing lock')
        self.lock.chmod(0o664)
        before = self.lock.stat()
        identity = cipd.android_site_identity(self.site)
        with cipd.chromium_site_lock(self.site, exclusive=True, inspect_git=False) as fd:
            self.assertTrue(os.path.samestat(os.fstat(fd), before))
            with self.assertRaisesRegex(ValueError, 'Untrusted single-account Android site lock'):
                cipd.android_build_uses_private_inputs(self.site, self.source, descriptor=fd,
                                                       expected_identity=identity)
        current = self.lock.stat()
        self.assertEqual((current.st_ino, current.st_mode, current.st_ctime_ns),
                         (before.st_ino, before.st_mode, before.st_ctime_ns))
        self.assertEqual(self.lock.read_bytes(), b'existing lock')

    def test_checkout_replacement_and_damaged_split_state_are_rejected(self):
        identity = cipd.android_site_identity(self.site)
        saved = self.source.rename(self.site / 'other-src')
        self.source.mkdir(mode=0o755)
        with self.assertRaisesRegex(ValueError, 'differs from the configured site'):
            cipd.open_legacy_android_site_lock(self.site, self.source, expected_identity=identity)
        self.source.rmdir()
        saved.rename(self.source)
        for marker in (cipd.SITE_REGISTRATION, '.aegis-android-sync-architecture',
                       '.aegis-private-build-AegisAndroid.json'):
            metadata = self.site / marker
            with self.subTest(marker=marker):
                metadata.symlink_to('missing')
                with self.assertRaises(ValueError):
                    cipd.open_legacy_android_site_lock(self.site, self.source, expected_identity=identity)
                self.assertFalse(self.lock.exists())
                metadata.unlink()

    def test_apk_begin_retires_stale_ninja_input_before_output_check(self):
        import android_apk

        self.make_output()
        stage = self.output.parent / '.aegis-access-input' / self.output.name
        stage.mkdir(parents=True)
        library = stage / 'libaegis_android_access_core.so'
        library.write_bytes(b'previous build')
        copy = self.output / 'copy'
        os.link(library, copy)
        with self.assertRaisesRegex(ValueError, 'hardlinks'):
            android_apk.verify_output_paths(self.source, self.output)
        argv = ['android_apk.py', 'begin', str(self.source), str(self.output), '--product-commit', 'a' * 40]
        with (patch.object(sys, 'argv', argv), patch.object(android_apk, 'check_site_lock'),
              patch.object(android_apk, 'site_lock_mode', return_value='exclusive'),
              patch.object(android_apk, 'source_identity', return_value={'product': {'commit': 'a' * 40}}) as identity):
            for expected in ([], ['--product-commit', ''], ['--product-commit', 'b' * 40]):
                with (self.subTest(expected=expected), patch.object(sys, 'argv', argv[:-2] + expected),
                      self.assertRaisesRegex(ValueError, 'Access core commit')):
                    android_apk.main()
                self.assertTrue(library.exists())
                self.assertFalse((self.output / android_apk.RECEIPT).exists())
            identity.reset_mock()
            android_apk.main()
            identity.assert_called_once_with(self.source, None)
        self.assertEqual(android_apk.read_receipt(self.output / android_apk.RECEIPT)['product']['commit'], 'a' * 40)
        self.assertFalse(stage.exists())
        self.assertEqual(copy.stat().st_nlink, 1)
        self.assertEqual(copy.read_bytes(), b'previous build')

    def test_access_input_guard_rejects_mounts_and_foreign_owners(self):
        stage = self.output.parent / '.aegis-access-input' / self.output.name
        stage.mkdir(parents=True)
        library = stage / 'libaegis_android_access_core.so'
        library.touch()

        def verify():
            cipd.require_legacy_android_output(self.site, self.source, stage, access_inputs=True)

        verify()
        for path in (stage.parent, stage, library):
            with self.subTest(path=path), self.other_owner(path), self.assertRaises(ValueError):
                verify()
            with (self.subTest(mount=path), patch.object(cipd.sys, 'platform', 'linux'),
                  patch.object(cipd, 'linux_mounts', return_value=[(b'0:1', Path('/'), path)]),
                  patch.object(cipd, 'require_owned_mount'), self.assertRaisesRegex(ValueError, 'Unexpected mount')):
                verify()

    def test_reused_output_validates_graph_and_artifacts(self):
        def verify():
            cipd.require_legacy_android_output(self.site, self.source, self.output)

        verify()  # Fresh output has no graph to validate.
        self.make_output()
        graph = self.output / 'obj/child.ninja'
        artifact = self.output / 'apks/ChromePublic.apk'
        graph.parent.mkdir(mode=0o755)
        artifact.parent.mkdir(mode=0o755)
        for path in (graph, artifact, self.output / 'args.gn', self.output / 'build.ninja', self.output / '.ninja_deps'):
            path.write_bytes(b'fixture')
            path.chmod(0o644)
        alias = graph.with_name('child-alias.ninja')
        alias.symlink_to(graph.name)
        (artifact.parent / 'graph.ninja').symlink_to('../obj/child.ninja')
        verify()
        for path in (self.output.parent, self.output, graph.parent, graph, artifact):
            with self.subTest(path=path):
                with self.other_owner(path), self.assertRaisesRegex(ValueError, 'Untrusted legacy Android output'):
                    verify()
                mode = stat.S_IMODE(path.stat().st_mode)
                path.chmod(mode | 0o020)
                try:
                    with self.assertRaisesRegex(ValueError, 'Untrusted legacy Android output'):
                        verify()
                finally:
                    path.chmod(mode)
        alias.unlink()
        alias.symlink_to(self.source / 'BUILD.gn')
        with self.assertRaisesRegex(ValueError, 'link leaves the checked build tree'):
            verify()
        alias.unlink()
        os.link(graph, self.root / 'shared.ninja')
        with self.assertRaisesRegex(ValueError, 'Untrusted legacy Android output'):
            verify()

    def test_generated_resource_names_stay_within_one_output_walk(self):
        self.make_output()
        (self.output / 'gen').mkdir(mode=0o755)
        (self.output / 'apks').mkdir(mode=0o755)
        resource = self.output / 'gen/chrome_public_apk__compile_resources_R.txt'
        resource.write_text('int string app_name 0x7f000001\n')
        resource.chmod(0o644)
        os.link(resource, self.output / 'apks/ChromePublic.apk.R.txt')
        os.link(resource, self.output / 'gen/archive.rtxt')
        self.assertEqual(resource.stat().st_nlink, 3)
        with patch.object(cipd.os, 'scandir', wraps=os.scandir) as scan:
            cipd.require_legacy_android_output(self.site, self.source, self.output)
        self.assertCountEqual([Path(call.args[0]) for call in scan.call_args_list],
                              [self.output, self.output / 'gen', self.output / 'apks'])

    def test_multiple_source_to_output_links_use_one_source_walk(self):
        self.make_output()
        assets = self.source / 'build'
        assets.mkdir(mode=0o755)
        for number in range(16):
            name = f'asset-{number}.txt'
            source = assets / name
            source.write_text(name)
            source.chmod(0o644)
            os.link(source, self.output / name)
            os.link(source, self.output / f'copy-{name}')
            os.link(source, assets / f'alias-{name}')
            self.assertEqual(source.stat().st_nlink, 4)
        with patch.object(cipd.os, 'scandir', wraps=os.scandir) as scan:
            cipd.require_legacy_android_output(self.site, self.source, self.output)
        self.assertCountEqual([Path(call.args[0]) for call in scan.call_args_list],
                              [self.output, self.source, assets])

    def test_links_in_other_outputs_and_untrusted_source_paths_do_not_count(self):
        self.make_output()
        graph = self.output / 'build.ninja'
        graph.touch(mode=0o644)
        os.link(graph, self.source / 'build-input')
        sibling = self.output.parent / 'AnotherBuild'
        writable = self.source / 'writable'
        outside = self.root / 'outside'
        git = self.source / '.git'
        for directory in (sibling, writable, outside, git):
            directory.mkdir(mode=0o755)
        writable.chmod(0o775)
        (self.source / 'redirect').symlink_to(outside, target_is_directory=True)
        for directory in (sibling, writable, outside, git):
            with self.subTest(directory=directory):
                alias = directory / 'alias.ninja'
                os.link(graph, alias)
                try:
                    with self.assertRaisesRegex(ValueError, 'unaccounted or changed hardlinks'):
                        cipd.require_legacy_android_output(self.site, self.source, self.output)
                finally:
                    alias.unlink()
        cipd.require_legacy_android_output(self.site, self.source, self.output)

    @unittest.skipUnless(sys.platform.startswith('linux') and os.geteuid() == 0,
                         'Linux root fixture for actual nonprivileged build and foreign ownership')
    def test_linux_copy_as_nonroot_and_foreign_output_ownership(self):
        builder, other = 24001, 24002
        self.make_output()
        self.root.chmod(0o755)
        for directory in (self.site, self.source, self.output.parent, self.output):
            os.chown(directory, builder, builder)
        builder_asset = self.source / 'builder-asset.txt'
        root_asset = self.source / 'root-asset.txt'
        for path in (builder_asset, root_asset):
            path.write_text(path.name)
            path.chmod(0o644)
        os.chown(builder_asset, builder, builder)
        command = ('ln -f "$1" "$2" 2>/dev/null || '
                   '(rm -rf "$2.tmp" && cp -af "$1" "$2.tmp" && mv -f "$2.tmp" "$2")')
        for path in (builder_asset, root_asset):
            dest = self.output / path.name
            subprocess.run(['sh', '-c', command, 'chromium-copy', path, dest], check=True, timeout=10,
                           user=builder, group=builder, extra_groups=[])
            self.assertEqual(dest.read_bytes(), path.read_bytes())
            if path == builder_asset or Path('/proc/sys/fs/protected_hardlinks').read_text().strip() == '0':
                self.assertTrue(path.samefile(dest))
            else:
                self.assertEqual(dest.stat().st_uid, builder)
                self.assertEqual(dest.stat().st_nlink, 1)
                self.assertFalse(path.samefile(dest))

        verify = [sys.executable, '-IB', '-c', '''import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from android_cipd import require_legacy_android_output
require_legacy_android_output(*map(Path, sys.argv[2:]))
''', str(Path(cipd.__file__).parent), str(self.site), str(self.source), str(self.output)]
        as_builder = {'user': builder, 'group': builder, 'extra_groups': [], 'capture_output': True, 'timeout': 10}
        result = subprocess.run(verify, **as_builder)
        self.assertEqual(result.returncode, 0, result.stderr)
        foreign = self.output / 'foreign.ninja'
        foreign.touch(mode=0o644)
        os.chown(foreign, other, other)
        result = subprocess.run(verify, **as_builder)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn(b'Untrusted legacy Android output', result.stderr)
        self.assertIn(b'foreign.ninja', result.stderr)
        foreign.unlink()
        foreign_source = self.source / 'foreign-source'
        foreign_source.mkdir(mode=0o755)
        os.chown(foreign_source, other, other)
        os.link(builder_asset, foreign_source / 'asset.txt')
        result = subprocess.run(verify, **as_builder)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn(b'unaccounted or changed hardlinks', result.stderr)

    def test_linux_default_acl_cannot_make_new_output_writable(self):
        def acl(mask):
            return struct.pack('<I', 2) + b''.join(struct.pack('<HHI', tag, permissions, 0xffffffff)
                                                  for tag, permissions in ((1, 7), (2, 6), (4, 5), (16, mask), (32, 5)))

        self.output.parent.mkdir(mode=0o755)
        with patch.object(cipd.sys, 'platform', 'linux'), patch.object(cipd, 'linux_mounts', return_value=[]):
            for mask in (4, 6):
                with self.subTest(mask=mask), patch.object(cipd, 'posix_acl', side_effect=lambda path, _: (
                        acl(mask) if path == self.output.parent else None)):
                    if mask == 4:
                        cipd.require_legacy_android_output(self.site, self.source, self.output)
                    else:
                        with self.assertRaisesRegex(ValueError, 'Untrusted legacy Android output'):
                            cipd.require_legacy_android_output(self.site, self.source, self.output)


@unittest.skipUnless(os.name == 'posix', 'Coordination requires POSIX UIDs and permission modes')
class ProtectedCoordinationTests(unittest.TestCase):
    """POSIX contract checks; real DAC/bind attacks live in snapshot tests."""
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.site = Path(temporary.name).resolve()
        self.source = self.site / 'src'
        self.source.mkdir()
        self.coordination = self.site / (cipd.COORDINATION_PREFIX + 'a' * 32)
        self.coordination.mkdir(mode=0o755)
        self.lock = self.site / '.aegis-cipd.lock'
        self.lock.touch()
        self.counter = self.coordination / 'android-build-counter.json'
        self.counter.write_text('{"number":7}')
        self.counter.chmod(0o600)
        self.registration = self.site / cipd.SITE_REGISTRATION
        self.registration.write_text(json.dumps({'schemaVersion': 1, 'siteId': 'a' * 32,
                                                 'syncUid': 24001, 'buildUid': 24002,
                                                 'coordinationInode': self.coordination.stat().st_ino,
                                                 'lockInode': self.lock.stat().st_ino}))
        self.registration.chmod(0o644)
        self.overrides = {self.source: {'uid': 24001}, self.coordination: {'uid': 24002},
                          self.counter: {'uid': 24002}}
        original_lstat, original_stat = Path.lstat, Path.stat
        administrator = self.site.stat().st_uid

        def metadata(result, path):
            changes = self.overrides.get(path, {})
            values = list(result)
            values[4] = changes.get('uid', 0 if result.st_uid == administrator else result.st_uid)
            values[0] = changes.get('mode', result.st_mode)
            return os.stat_result(values)

        for method, original in (('lstat', original_lstat), ('stat', original_stat)):
            def read_metadata(path, *args, original=original, **kwargs):
                return metadata(original(path, *args, **kwargs), path)
            replacement = patch.object(Path, method, autospec=True, side_effect=read_metadata)
            replacement.start()
            self.addCleanup(replacement.stop)

    def test_registered_missing_or_replaced_state_never_falls_back_to_legacy(self):
        self.assertEqual(cipd.site_coordination(self.site, protected=True), self.coordination)
        for path in (self.registration, self.coordination, self.lock):
            with self.subTest(path=path.name):
                saved = path.rename(self.site / 'saved')
                try:
                    with self.assertRaises(ValueError):
                        cipd.site_coordination(self.site)
                    if path == self.coordination:
                        path.mkdir(mode=0o755)
                    else:
                        path.write_bytes(saved.read_bytes())
                    with self.assertRaises(ValueError):
                        # A copied registration alone cannot authorize a new inode.
                        if path == self.registration:
                            self.overrides[path] = {'uid': 24001}
                        cipd.site_coordination(self.site)
                finally:
                    self.overrides.pop(self.registration, None)
                    if path.is_dir():
                        path.rmdir()
                    elif path.exists():
                        path.unlink()
                    saved.rename(path)

    def test_registered_checkout_keeps_registered_builder_and_existing_lock(self):
        import fcntl

        identity = cipd.android_site_identity(self.site)
        with self.lock.open('rb') as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
            with patch.object(cipd.os, 'geteuid', return_value=24001):
                with self.assertRaisesRegex(ValueError, 'administrator-registered build UID'):
                    cipd.android_build_uses_private_inputs(self.site, self.source, descriptor=lock.fileno(),
                                                          expected_identity=identity)
            with patch.object(cipd.os, 'geteuid', return_value=24002):
                self.assertTrue(cipd.android_build_uses_private_inputs(self.site, self.source, descriptor=lock.fileno(),
                                                                      expected_identity=identity))
                with self.assertRaisesRegex(ValueError, 'require their existing lock'):
                    cipd.open_legacy_android_site_lock(self.site, self.source, expected_identity=identity)

    def test_sync_owned_or_writable_coordination_is_rejected(self):
        for value in ({'uid': 24001}, {'uid': 24002, 'mode': stat.S_IFDIR | 0o2770}):
            with self.subTest(value=value):
                self.overrides[self.coordination] = value
                with self.assertRaisesRegex(ValueError, 'replaced or is writable'):
                    cipd.site_coordination(self.site)

    def test_counter_requires_builder_ownership_and_no_sync_write(self):
        self.assertEqual(cipd.android_counter_path(self.site), self.counter)
        for value in ({'uid': 24001}, {'uid': 24002, 'mode': stat.S_IFREG | 0o660}):
            with self.subTest(value=value):
                self.overrides[self.counter] = value
                with self.assertRaisesRegex(ValueError, 'builder-owned and nonwritable'):
                    cipd.android_counter_path(self.site)

    def test_source_cannot_claim_administrator_registration(self):
        self.overrides[self.source] = {'uid': self.site.stat().st_uid}
        with self.assertRaisesRegex(ValueError, 'trusted-administrator'):
            cipd.site_coordination(self.site, protected=True)

    def test_a_different_source_owner_does_not_make_an_untrusted_root_an_administrator(self):
        self.overrides[self.site] = {'uid': 24003}
        with self.assertRaisesRegex(ValueError, 'trusted-administrator UID 0'):
            cipd.site_coordination(self.site, protected=True)

    def test_formal_requires_protected_registration_while_single_account_can_drain(self):
        self.registration.unlink()
        with self.assertRaisesRegex(ValueError, 'restore the protected'):
            cipd.site_coordination(self.site)
        self.overrides[self.source] = {'uid': self.site.stat().st_uid}
        self.assertEqual(cipd.site_coordination(self.site), self.coordination)
        with self.assertRaisesRegex(ValueError, 'protected split-account'):
            cipd.site_coordination(self.site, protected=True)
        with self.assertRaisesRegex(ValueError, 'protected split-account'):
            cipd.consume_android_number(self.site, 8, '0.8.0', '41', None)
        self.assertEqual(json.loads(self.counter.read_bytes())['number'], 7)

    def test_candidate_lock_distinguishes_desktop_only_site_from_missing_android_registration(self):
        self.assertEqual(cipd.candidate_lock_path(self.site), self.coordination / '.aegis-ci-lock')
        self.registration.unlink()
        with self.assertRaisesRegex(ValueError, 'restore the protected'):
            cipd.candidate_lock_path(self.site)
        self.counter.unlink()
        self.coordination.rmdir()
        architecture = self.site / '.aegis-android-sync-architecture'
        architecture.symlink_to('missing')
        with self.assertRaisesRegex(ValueError, 'restore the protected'):
            cipd.candidate_lock_path(self.site)
        architecture.unlink()
        self.overrides[self.site] = {'uid': 0, 'mode': stat.S_IFDIR | 0o2775}
        self.assertEqual(cipd.candidate_lock_path(self.site), self.site / '.aegis-ci-lock')
        with self.assertRaisesRegex(ValueError, 'restore the protected'):
            cipd.candidate_lock_path(self.site, android=True)

    def test_generic_site_lease_accepts_desktop_split_ownership_and_keeps_the_lock(self):
        import fcntl

        self.registration.unlink()
        self.counter.unlink()
        self.coordination.rmdir()
        # An ordinary output with a delivery-shaped name is not a reservation.
        (self.source / 'out/AegisAndroidDelivery-41-1').mkdir(parents=True)
        inode = self.lock.stat().st_ino
        with cipd.chromium_site_lock(self.site, exclusive=True, android=False) as fd:
            self.assertEqual(os.fstat(fd).st_ino, inode)
            cipd.require_unreserved_checkout(self.site, android=False)
            with self.lock.open('rb') as other, self.assertRaises(BlockingIOError):
                fcntl.flock(other, fcntl.LOCK_SH | fcntl.LOCK_NB)
            with self.assertRaisesRegex(ValueError, 'restore the protected'):
                cipd.check_site_lock(self.site, fd)
            candidate = self.site / '.aegis-ci-lock'
            candidate.mkdir()
            with self.assertRaisesRegex(ValueError, 'candidate operation'):
                cipd.require_unreserved_checkout(self.site, android=False)

        self.lock.unlink()
        with cipd.chromium_site_lock(self.site, exclusive=True, android=False) as fd:
            self.assertTrue(os.path.samestat(os.fstat(fd), self.lock.stat()))

    def test_generic_site_lease_rejects_missing_registration_with_android_evidence(self):
        with cipd.chromium_site_lock(self.site, exclusive=True, android=False):
            cipd.require_unreserved_checkout(self.site, android=False)
            reservation = self.coordination / (cipd.RESERVATION_PREFIX + '41-active')
            reservation.touch()
            with self.assertRaisesRegex(ValueError, 'delivery run 41'):
                cipd.require_unreserved_checkout(self.site, android=False)
            reservation.unlink()
        self.registration.unlink()
        with self.assertRaisesRegex(ValueError, 'restore the protected'):
            cipd.open_site_lock(self.site, android=False)
        self.counter.unlink()
        self.coordination.rmdir()
        self.lock.unlink()

        markers = (self.site / '.aegis-android-sync-architecture',
                   self.site / (cipd.RESERVATION_PREFIX + '41-active'),
                   self.site / '.aegis-private-build-AegisAndroid.json',
                   self.source / 'out/AegisAndroidDelivery-41-1/.aegis-producer',
                   self.site / ('src.next/out/.AegisAndroidDelivery-41-1.retiring-' + 'a' * 40))
        for marker in markers:
            with self.subTest(marker=marker):
                marker.parent.mkdir(parents=True, exist_ok=True)
                marker.symlink_to('missing')
                try:
                    with self.assertRaisesRegex(ValueError, 'restore the protected'):
                        cipd.open_site_lock(self.site, exclusive=True, create=True, android=False)
                    self.assertFalse(self.lock.exists())
                    with self.assertRaisesRegex(ValueError, 'restore the protected'):
                        cipd.require_unreserved_checkout(self.site, android=False)
                finally:
                    marker.unlink()

    def test_generic_site_lease_rejects_invalid_registration(self):
        self.registration.unlink()
        self.registration.symlink_to('missing')
        with self.assertRaisesRegex(ValueError, 'registration must be protected'):
            cipd.open_site_lock(self.site, android=False)
        self.registration.unlink()
        self.registration.write_text('{}')
        self.registration.chmod(0o644)
        with self.assertRaisesRegex(ValueError, 'Invalid protected Android site registration'):
            cipd.require_unreserved_checkout(self.site, android=False)

    def test_registered_packaging_with_missing_proof_requires_explicit_private_root(self):
        from android_build_snapshot import private_packaging_required

        output = self.site / 'src/out/AegisAndroid'
        with patch.object(cipd.os, 'geteuid', return_value=24002):
            with patch('android_build_snapshot.runpy.run_path', return_value={}):
                for parent in (None, self.site):
                    with self.assertRaisesRegex(ValueError, 'versioned recursive dependency verifier'):
                        private_packaging_required(self.site, output, parent)
            with patch('android_build_snapshot.require_product_verifier'):
                with self.assertRaisesRegex(ValueError, 'Restore AEGIS_ANDROID_PRIVATE_BUILD_ROOT'):
                    private_packaging_required(self.site, output, None)
                self.assertTrue(private_packaging_required(self.site, output, self.site))

    def test_verified_sync_accepts_the_registered_sync_uid_and_administrator_sticky_root(self):
        self.overrides[self.site] = {'uid': 0, 'mode': stat.S_IFDIR | 0o1777}
        with patch.object(cipd.os, 'geteuid', return_value=24001):
            identity = cipd.verified_sync_site(self.site)
            self.assertEqual(identity['registration']['syncUid'], 24001)
            self.assertEqual(identity['registration']['buildUid'], 24002)
            saved = self.registration.rename(self.site / 'saved-registration')
            self.registration.write_bytes(saved.read_bytes())
            self.registration.chmod(0o644)
            self.assertNotEqual(cipd.verified_sync_site(self.site), identity)
            self.registration.unlink()
            with self.assertRaisesRegex(ValueError, 'restore the protected'):
                cipd.verified_sync_site(self.site)

    def test_verified_sync_rejects_the_builder_and_unprotected_registered_state(self):
        with patch.object(cipd.os, 'geteuid', return_value=24002):
            with self.assertRaisesRegex(ValueError, 'registered sync UID'):
                cipd.verified_sync_site(self.site)
        with patch.object(cipd.os, 'geteuid', return_value=24001):
            for path, changes in ((self.site, {'uid': 0, 'mode': stat.S_IFDIR | 0o777}),
                                  (self.registration, {'uid': 24001}),
                                  (self.coordination, {'uid': 24002, 'mode': stat.S_IFDIR | 0o2770})):
                with self.subTest(path=path):
                    previous = self.overrides.get(path)
                    self.overrides[path] = changes
                    try:
                        with self.assertRaises(ValueError):
                            cipd.verified_sync_site(self.site)
                    finally:
                        if previous is None:
                            self.overrides.pop(path)
                        else:
                            self.overrides[path] = previous


@unittest.skipUnless(os.name == 'posix', 'Desktop shell entry points use a POSIX site lease')
class DesktopEntryPointTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        self.site = root / 'site'
        self.source = self.site / 'src'
        self.hook = self.source / '.git/hooks/pre-commit'
        self.hook.parent.mkdir(parents=True)
        self.deps = self.source / 'DEPS'
        self.deps.write_text('deps = {}\n')
        self.lock = self.site / '.aegis-cipd.lock'
        self.lock.touch()
        self.config = self.site / '.gclient'
        self.url = 'file:///fixture/chromium'
        self.desktop = {'name': 'src', 'url': self.url}
        self.config.write_text(f'solutions = {[self.desktop]!r}\n')
        self.calls = root / 'calls'
        self.scripts = root / 'apps/browser/scripts'
        (self.scripts / 'ci').mkdir(parents=True)
        scripts = Path(cipd.__file__).resolve().parents[1]
        for name in ('common.sh', 'fetch-chromium.sh', 'build.sh', 'build-release.sh', 'ci/android_cipd.py'):
            shutil.copyfile(scripts / name, self.scripts / name)
        # Supply only fixture identities and mount records to the Linux guards.
        with (self.scripts / 'ci/android_cipd.py').open('a') as stream:
            stream.write("""
sys.platform = 'linux'
fixture_src = Path(os.environ['CHROMIUM_ROOT']).resolve() / 'src'
physical_lstat = Path.lstat

def fixture_lstat(path):
    entry = physical_lstat(path)
    if path == fixture_src and os.environ['TEST_SPLIT_SITE'] == '1':
        fields = list(entry)
        fields[stat.ST_UID] += 1
        return os.stat_result(fields)
    return entry

Path.lstat = fixture_lstat

def linux_mounts():
    if os.environ.get('TEST_MOUNTED_SRC') == '1':
        yield b'0:0', Path('/'), fixture_src
""")
        (self.scripts / 'fix-vpython-network.sh').write_text(':\n')
        (self.scripts / 'verify-build-source.py').write_text(
            'import os, sys\n'
            'src = os.path.realpath(os.path.join(os.environ["CHROMIUM_ROOT"], "src"))\n'
            'if not sys.dont_write_bytecode or sys.argv[1:] != ["--source", src]:\n'
            '    sys.exit(f"Unexpected verify-build-source args: {sys.argv!r}")\n')
        (self.scripts / 'verify-file-viewer-resources.py').write_text(
            'import os, sys\n'
            'src = os.path.realpath(os.path.join(os.environ["CHROMIUM_ROOT"], "src"))\n'
            'out = os.path.join(src, "out", "AegisRelease")\n'
            'if not sys.dont_write_bytecode or sys.argv[1:] != [\n'
            '        "--product", "--src", src, "--out", out, os.path.join(out, "Aegis Browser.app")]:\n'
            '    sys.exit(f"Unexpected verify-file-viewer-resources args: {sys.argv!r}")\n')
        self.pin = 'a' * 40
        (self.scripts.parent / 'CHROMIUM_COMMIT').write_text(self.pin + '\n')
        (self.scripts.parent / 'CHROMIUM_VERSION').write_text('158.0.0.0\n')
        args = self.scripts.parent / 'args'
        args.mkdir()
        for name in ('aegis.gn', 'aegis-release.gn'):
            (args / name).touch()
        self.marker = self.scripts.parent / '.chromium-root'

        tools = root / 'bin'
        tools.mkdir()
        for name in ('gclient.py', 'detect_host_arch.py', 'vpython.toml'):
            (tools / name).touch()
        base_python = Path(getattr(sys, '_base_executable', sys.executable)).resolve()
        shebang = f'#!{base_python} -S\n' if ' ' not in str(base_python) else f'#!{base_python}\n'
        tool = tools / 'fixture-tool'
        tool.write_text(shebang + """import ast, fcntl, json, os, sys
from pathlib import Path

src = Path(os.environ['CHROMIUM_ROOT']) / 'src'
pin = os.environ['TEST_PIN']
arch = os.environ['TEST_ARCH']
name = os.environ.pop('AEGIS_FIXTURE_TOOL', '') or Path(sys.argv[0]).name
args = sys.argv[1:]

def record(operation):
    with (src.parent / '.aegis-cipd.lock').open('rb') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            pass
        else:
            sys.exit('Expected the exclusive site lease')
    with Path(os.environ['TEST_CALLS']).open('a') as trace:
        print(operation, file=trace)

if name == 'uname':
    print('Linux' if args == ['-s'] else 'aarch64')
elif name == 'cipd' and args == ['expand-package-name', 'infra/3pp/tools/gperf/${platform}']:
    print('infra/3pp/tools/gperf/linux-' + {'x64': 'amd64', 'arm64': 'arm64'}[arch])
elif name == 'vpython3':
    operation = args[7]
    record(operation)
    if operation == 'getdep':
        print(arch)
    elif operation == 'getconfig':
        config = Path(os.environ['GCLIENT_FILE'])
        if os.environ.get('TEST_DEFAULT_CONFIG') == '1':
            assert Path.cwd() != src.parent and not (src.parent / config).exists()
        tree = ast.parse(config.read_bytes())
        print(json.dumps({item.targets[0].id: ast.literal_eval(item.value) for item in tree.body}))
    elif operation == 'sync':
        assert Path.cwd() == src.parent and args[-2:] == ['--revision', 'src@' + pin]
    else:
        sys.exit(f'Unexpected gclient operation: {operation}')
elif name == 'git' or (name == 'fixture-tool' and 'TEST_REAL_GIT' in os.environ):
    if real_git := os.environ.get('TEST_REAL_GIT'):
        if 'fetch' in args:
            record('fetch')
            sys.exit('The fixture pins are already available locally')
        if args[2:3] in (['checkout'], ['remote'], ['reset'], ['update-index']):
            record(args[2])
        os.execv(real_git, [real_git, *args])
    if args[-1] == 'safe.directory':
        sys.exit(1)
    if args[-1] == '--show-toplevel':
        print(src)
    elif args[-1] in ('--absolute-git-dir', '--git-common-dir'):
        print(src / '.git')
    elif args[-3:] == ['rev-parse', '--verify', 'HEAD']:
        print(pin)
    elif args[-2:] == ['show', 'HEAD:DEPS']:
        sys.stdout.buffer.write((src / 'DEPS').read_bytes())
    elif args[-4:] == ['ls-tree', 'HEAD', '--', 'DEPS']:
        print('100644 blob fixture DEPS')
    elif args == ['diff', '--cached', '--quiet', '--', 'DEPS']:
        pass
    elif args[2:4] == ['remote', 'set-url'] or args[2:3] == ['update-index']:
        record(args[2])
    elif args[-5:] != ['config', '--no-includes', '--show-scope', '--null', '--list']:
        sys.exit(f'Unexpected Git command: {args}')
elif name in ('gn', 'autoninja'):
    record(name)
    if name == 'autoninja' and Path(args[1]).name == 'AegisRelease':
        (Path(args[1]) / 'Aegis Browser.app').mkdir()
elif name == 'node':
    assert os.environ['GIT_OPTIONAL_LOCKS'] == '0'
else:
    sys.exit(f'Unexpected fixture tool: {name} {args}')
""")
        tool.chmod(0o755)
        uname_stub = tools / 'uname'
        uname_stub.write_text('#!/usr/bin/env bash\nif [[ "${1:-}" == -s ]]; then echo Linux; else echo aarch64; fi\n')
        uname_stub.chmod(0o755)
        cipd_stub = tools / 'cipd'
        cipd_stub.write_text(
            '#!/usr/bin/env bash\n'
            'if [[ "$#" -eq 2 && "$1" == expand-package-name && "$2" == \'infra/3pp/tools/gperf/${platform}\' ]]; then\n'
            '  case "${TEST_ARCH:-}" in\n'
            '    x64) echo infra/3pp/tools/gperf/linux-amd64; exit 0 ;;\n'
            '    arm64) echo infra/3pp/tools/gperf/linux-arm64; exit 0 ;;\n'
            '  esac\n'
            'fi\n'
            'AEGIS_FIXTURE_TOOL=cipd exec "$(dirname "$0")/fixture-tool" "$@"\n'
        )
        cipd_stub.chmod(0o755)
        node_stub = tools / 'node'
        node_stub.write_text('#!/usr/bin/env bash\n[[ "${GIT_OPTIONAL_LOCKS:-}" == 0 ]]\n')
        node_stub.chmod(0o755)
        git_stub = tools / 'git'
        git_stub.write_text(
            '#!/usr/bin/env bash\n'
            'if [[ -n "${TEST_REAL_GIT:-}" ]]; then\n'
            '  case " $* " in\n'
            '    *" fetch "*|*" checkout "*|*" remote "*|*" reset "*|*" update-index "*) ;;\n'
            '    *) exec "$TEST_REAL_GIT" "$@" ;;\n'
            '  esac\n'
            '  AEGIS_FIXTURE_TOOL=git exec "$(dirname "$0")/fixture-tool" "$@"\n'
            'fi\n'
            'last="${!#:-}"\n'
            'case "$last" in\n'
            '  safe.directory) exit 1 ;;\n'
            '  --show-toplevel) printf \'%s\\n\' "$CHROMIUM_ROOT/src"; exit 0 ;;\n'
            '  --absolute-git-dir|--git-common-dir) printf \'%s\\n\' "$CHROMIUM_ROOT/src/.git"; exit 0 ;;\n'
            'esac\n'
            'if [[ "$#" -ge 3 && "${*: -3}" == "rev-parse --verify HEAD" ]]; then\n'
            '  printf \'%s\\n\' "$TEST_PIN"; exit 0\n'
            'elif [[ "$#" -ge 2 && "${*: -2}" == "show HEAD:DEPS" ]]; then\n'
            '  cat "$CHROMIUM_ROOT/src/DEPS"; exit 0\n'
            'elif [[ "$#" -ge 4 && "${*: -4}" == "ls-tree HEAD -- DEPS" ]]; then\n'
            '  echo "100644 blob fixture DEPS"; exit 0\n'
            'elif [[ "$*" == "diff --cached --quiet -- DEPS" ]]; then\n'
            '  exit 0\n'
            'elif [[ "$#" -ge 5 && "${*: -5}" == "config --no-includes --show-scope --null --list" ]]; then\n'
            '  exit 0\n'
            'fi\n'
            'AEGIS_FIXTURE_TOOL=git exec "$(dirname "$0")/fixture-tool" "$@"\n'
        )
        git_stub.chmod(0o755)
        for name in ('gclient', 'vpython3', 'gn', 'autoninja'):
            (tools / name).symlink_to(tool.name)
        default_home = root / 'default-home'
        default_home.mkdir()
        self.env = {'PATH': str(tools) + os.pathsep + os.environ['PATH'], 'HOME': str(default_home),
                    'DEPOT_TOOLS_DIR': str(tools),
                    'CHROMIUM_ROOT': str(self.site), 'CHROMIUM_SRC_URL': self.url, 'GIT_ALLOW_PROTOCOL': '',
                    'GCLIENT_MAX_ATTEMPTS': '1', 'FETCH_MAX_ATTEMPTS': '1', 'TEST_PIN': self.pin,
                    'TEST_ARCH': 'x64', 'TEST_SPLIT_SITE': '1', 'TEST_CALLS': str(self.calls),
                    'http_proxy': 'http://127.0.0.1:1', 'https_proxy': 'http://127.0.0.1:1'}

    def run_script(self, script, *args, timeout=240, **env):
        self.calls.unlink(missing_ok=True)
        with subprocess.Popen(['bash', str(self.scripts / script), *args], env={**self.env, **env},
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True) as proc:
            try:
                stdout, stderr = proc.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.communicate()
                raise
            return subprocess.CompletedProcess(proc.args, proc.returncode, stdout, stderr)

    def install_hook(self):
        self.hook.write_text('placeholder\n')
        self.hook.chmod(0o755)

    def test_split_owner_desktop_fetch_keeps_existing_lock(self):
        inode = self.lock.stat().st_ino
        product = self.scripts.parent
        self.addCleanup(product.chmod, stat.S_IMODE(product.stat().st_mode))
        product.chmod(0o555)
        for generated in (False, True):
            with self.subTest(generated=generated):
                if generated:
                    self.config.unlink()
                result = self.run_script('fetch-chromium.sh', '--sync-only', TEST_DEFAULT_CONFIG=str(int(generated)))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(f'Chromium tree ready at {self.source}\n'.encode(), result.stdout)
                self.assertEqual(self.calls.read_text().splitlines(),
                                 ['getdep', 'getconfig', 'remote', 'update-index', 'update-index', 'sync'])
                self.assertEqual(self.lock.stat().st_ino, inode)
                self.assertTrue(self.config.is_file())
                self.assertFalse(self.marker.exists())

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Linux fetch site lock bootstrap')
    def test_same_account_fetch_bootstraps_an_android_compatible_lock(self):
        self.lock.unlink()
        self.site.chmod(0o755)
        self.source.chmod(0o755)
        result = self.run_script('fetch-chromium.sh', '--sync-only', TEST_SPLIT_SITE='0')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('sync', self.calls.read_text().splitlines())
        mode = stat.S_IMODE(self.lock.stat().st_mode)
        self.assertFalse(mode & 0o022, f'New legacy lock has mode {mode:04o}')
        identity = cipd.android_site_identity(self.site)
        with cipd.chromium_site_lock(self.site, exclusive=False) as fd:
            self.assertFalse(cipd.android_build_uses_private_inputs(self.site, self.source, descriptor=fd,
                                                                   expected_identity=identity))

    def test_fetch_records_implicitly_discovered_checkout(self):
        home = self.site.parent / 'home'
        default = home / 'Projects/GCSA-aegis-build/macos'
        default.parent.mkdir(parents=True)
        default.symlink_to(self.site, target_is_directory=True)
        self.env.pop('CHROMIUM_ROOT')
        result = self.run_script('fetch-chromium.sh', '--sync-only', HOME=str(home))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.marker.read_text(), f'{self.site}\n')

        default.unlink()
        self.marker.write_text(f'{self.site}/.\n')
        result = self.run_script('fetch-chromium.sh', '--sync-only', HOME=str(home), CHROMIUM_ROOT='')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.marker.read_text(), f'{self.site}\n')

    def test_pin_switch_authenticates_the_outgoing_chromium_and_v8_profile(self):
        native_git = (_resolve_darwin_native_git() if sys.platform == 'darwin' else None) or shutil.which('git')
        git_env = {**self.env, 'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': os.devnull}
        v8 = self.source / 'v8'
        v8.mkdir()
        product = self.scripts.parent
        for name in ('ci/candidate.py', 'release-contract.py', 'macos_sparkle.py', 'android_version.py'):
            shutil.copyfile(Path(cipd.__file__).resolve().parents[1] / name, self.scripts / name)

        def git(repo, *args):
            return subprocess.check_output([native_git, '-C', str(repo), *args], env=git_env,
                                           stderr=subprocess.PIPE)

        def head(repo):
            return git(repo, 'rev-parse', 'HEAD').strip().decode()

        for repo in (product.parents[1], self.source, v8):
            git(repo, 'init', '-q')
            for key, value in (('user.name', 'Fixture'), ('user.email', 'test@example.invalid'),
                               ('core.autocrlf', 'false'), ('commit.gpgsign', 'false')):
                git(repo, 'config', key, value)
        git(self.source, 'remote', 'add', 'origin', 'file:///fixture/previous-origin')
        (v8 / 'input').write_bytes(b'base\n')
        git(v8, 'add', 'input')
        git(v8, 'commit', '-qm', 'V8 base')
        v8_base = head(v8)
        git(self.source, 'update-index', '--add', '--cacheinfo', f'160000,{v8_base},v8')
        (self.source / 'input').write_bytes(b'base\n')
        git(self.source, 'add', 'DEPS', 'input')
        git(self.source, 'commit', '-qm', 'Chromium desktop base')
        desktop_pin = head(self.source)
        git(self.source, 'commit', '--allow-empty', '-qm', 'Chromium Android base')
        android_pin = head(self.source)

        pairs = {}
        for name, base, directory in (('desktop', desktop_pin, 'patches'),
                                      ('android', android_pin, 'patches-android')):
            git(self.source, 'checkout', '-q', '--detach', base)
            git(v8, 'checkout', '-q', '--detach', v8_base)
            for repo, folder in ((self.source, product / directory), (v8, product / directory / 'v8')):
                folder.mkdir(exist_ok=True)
                (repo / 'input').write_bytes(f'{name}\n'.encode())
                git(repo, 'commit', '-qm', f'{name} patch', '--', 'input')
                (folder / 'fixture.patch').write_bytes(git(repo, 'format-patch', '-1', '--stdout'))
                (folder / 'series').write_bytes(b'fixture.patch\n')
            pairs[name] = (head(self.source), head(v8))
        (product / 'CHROMIUM_COMMIT').write_text(desktop_pin + '\n')
        pin = product / 'ci-pins/android.json'
        pin.parent.mkdir()
        pin.write_text(json.dumps({'version': '158.0.0.1', 'commit': android_pin,
                                   'patchDirectory': 'patches-android'}))
        git(product, 'add', 'CHROMIUM_COMMIT', 'ci-pins', 'patches', 'patches-android')
        git(product, 'commit', '-qm', 'Commit both product profiles')

        def select_pair(chromium, v8_head):
            git(self.source, 'checkout', '-q', '--detach', chromium)
            git(v8, 'checkout', '-q', '--detach', v8_head)

        def state():
            return (head(self.source), head(v8), git(self.source, 'remote', 'get-url', 'origin'),
                    (self.source / '.git/index').read_bytes(), (v8 / '.git/index').read_bytes(),
                    self.deps.read_bytes(), (self.source / 'input').read_bytes(),
                    (v8 / 'input').read_bytes(), self.config.read_bytes())

        def fetch(target):
            return self.run_script('fetch-chromium.sh', '--sync-only', timeout=300, **{
                **git_env, 'TEST_REAL_GIT': native_git, 'TEST_SPLIT_SITE': '0', 'TEST_PIN': target})

        desktop_config = self.config.read_text()
        android_config = desktop_config + "target_os = ['android']\n"
        self.config.write_text(android_config)
        desktop_chromium, desktop_v8 = pairs['desktop']
        _, android_v8 = pairs['android']
        (v8 / 'input').write_bytes(b'unrecognized\n')
        git(v8, 'commit', '--amend', '-qm', 'Unrecognized V8 revision', '--', 'input')
        unknown_v8 = head(v8)
        for case, v8_head, message in (
                ('mixed', android_v8, b'authenticated outgoing patch series'),
                ('unknown', unknown_v8, b'authenticated outgoing patch series'),
                ('uncommitted', desktop_v8, b'local V8 changes')):
            with self.subTest(case=case):
                select_pair(desktop_chromium, v8_head)
                if case == 'uncommitted':
                    (v8 / 'input').write_bytes(b'local edit\n')
                before = state()
                result = fetch(android_pin)
                after = state()
                if case == 'uncommitted':
                    git(v8, 'restore', '--worktree', 'input')
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(message, result.stderr)
                self.assertEqual(after, before)
                self.assertEqual(self.calls.read_text().splitlines(), ['getdep', 'getconfig'])

        for outgoing, target, config in (('desktop', android_pin, android_config),
                                         ('android', desktop_pin, desktop_config)):
            with self.subTest(outgoing=outgoing):
                select_pair(*pairs[outgoing])
                self.config.write_text(config)
                result = fetch(target)
                self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
                self.assertEqual(head(self.source), target)
                self.assertEqual(self.calls.read_text().splitlines(),
                                 ['getdep', 'getconfig', 'update-index', 'update-index', 'remote',
                                  'checkout', 'update-index', 'update-index', 'sync'])

    def test_split_owner_fetch_checks_registration_after_profile_selection(self):
        android_var = {'checkout_android': True}
        for contents in (
                f"target_os = ['android']\nsolutions = {[self.desktop]!r}\n",
                f"target_os = ['android']\nsolutions = {[dict(self.desktop, custom_vars={'checkout_android': False})]!r}\n",
                f"solutions = {[self.desktop, {'name': 'sibling', 'custom_vars': android_var}]!r}\n"):
            with self.subTest(config=contents):
                self.config.write_text(contents)
                result = self.run_script('fetch-chromium.sh', '--sync-only')
                self.assertIn(b'restore the protected Android site registration', result.stderr)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(self.calls.read_text().splitlines(), ['getdep', 'getconfig'])
                self.assertEqual(self.config.read_text(), contents)
                self.assertEqual(self.deps.read_text(), 'deps = {}\n')
                self.assertFalse(self.marker.exists())

    def test_fetch_respects_existing_android_evidence_before_probing(self):
        (self.site / '.aegis-android-sync-architecture').write_text('x64\n')
        result = self.run_script('fetch-chromium.sh', '--sync-only')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b'restore the protected Android site registration', result.stderr)
        self.assertFalse(self.calls.exists())

    def test_arm64_fetch_checks_the_canonical_profile_when_using_alternate_config(self):
        (self.site / '.gclient-desktop').write_bytes(self.config.read_bytes())
        contents = self.config.read_text() + "target_os = ['android']\n"
        self.config.write_text(contents)
        result = self.run_script('fetch-chromium.sh', '--sync-only', TEST_ARCH='arm64',
                                 GCLIENT_FILE='.gclient-desktop')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b'Android sync requires Linux x64 gclient and CIPD', result.stderr)
        self.assertEqual(self.calls.read_text().splitlines(), ['getdep', 'getconfig', 'getconfig'])
        self.assertEqual(self.config.read_text(), contents)
        self.assertEqual(self.deps.read_text(), 'deps = {}\n')
        self.assertFalse(self.marker.exists())

    def test_desktop_builds_keep_the_lease_with_an_installed_hook(self):
        import fcntl

        self.install_hook()
        for script in ('build.sh', 'build-release.sh'):
            with self.subTest(script=script):
                with self.lock.open('rb') as holder:
                    fcntl.flock(holder, fcntl.LOCK_SH)
                    result = self.run_script(script)
                    self.assertIn(b'Another Chromium sync or CIPD verification holds', result.stderr)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertFalse(self.calls.exists())
                result = self.run_script(script)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.calls.read_text().splitlines(), ['gn', 'autoninja'])

    def test_installed_hook_keeps_source_writers_and_android_sites_strict(self):
        self.install_hook()
        fetch = self.run_script('fetch-chromium.sh', '--sync-only')
        self.assertNotEqual(fetch.returncode, 0)
        self.assertIn(b'Executable Git hooks are not allowed', fetch.stderr)
        self.assertFalse(self.calls.exists())
        (self.site / '.aegis-android-sync-architecture').write_text('x64\n')
        for script in ('build.sh', 'build-release.sh'):
            with self.subTest(script=script):
                result = self.run_script(script, TEST_SPLIT_SITE='0')
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(b'Executable Git hooks are not allowed', result.stderr)
                self.assertFalse(self.calls.exists())

    def test_desktop_builds_check_reservations_and_mounts_with_an_installed_hook(self):
        self.install_hook()
        reservation = self.site / '.aegis-ci-lock'
        for script in ('build.sh', 'build-release.sh'):
            with self.subTest(script=script):
                reservation.mkdir()
                result = self.run_script(script)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(b'candidate operation requires its existing checkout lock', result.stderr)
                self.assertFalse(self.calls.exists())
                reservation.rmdir()
                result = self.run_script(script, TEST_MOUNTED_SRC='1')
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(b'mounted Android source', result.stderr)
                self.assertFalse(self.calls.exists())

    def test_desktop_linked_worktree_keeps_lock_reservation_and_mount_checks(self):
        import fcntl

        repo = self.site.parent / 'repository'
        repo.mkdir()
        native_git = shutil.which('git')

        def git(*args):
            return cipd.run_tool([native_git, '-C', str(repo), *args]).strip()

        git('init', '-q')
        git('-c', 'user.name=Fixture', '-c', 'user.email=test@example.invalid',
            '-c', 'commit.gpgSign=false', 'commit', '--allow-empty', '-qm', 'desktop fixture')
        shutil.rmtree(self.source)
        git('worktree', 'add', '-q', '--detach', str(self.source), 'HEAD')
        env = {'TEST_REAL_GIT': native_git, 'TEST_SPLIT_SITE': '0'}
        for script in ('build.sh', 'build-release.sh'):
            with self.subTest(script=script):
                with self.lock.open('rb') as holder:
                    fcntl.flock(holder, fcntl.LOCK_SH)
                    result = self.run_script(script, **env)
                    self.assertIn(b'Another Chromium sync or CIPD verification holds', result.stderr)
                    self.assertFalse(self.calls.exists())
                reserved = self.site / '.aegis-ci-lock'
                reserved.mkdir()
                result = self.run_script(script, **env)
                self.assertIn(b'candidate operation requires its existing checkout lock', result.stderr)
                self.assertFalse(self.calls.exists())
                reserved.rmdir()
                result = self.run_script(script, **env, TEST_MOUNTED_SRC='1')
                self.assertIn(b'mounted Android source', result.stderr)
                self.assertFalse(self.calls.exists())
                result = self.run_script(script, **env)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.calls.read_text().splitlines(), ['gn', 'autoninja'])

        with patch.object(cipd.sys, 'platform', 'linux'), patch.object(cipd, 'linux_mounts', return_value=[]):
            with self.assertRaisesRegex(ValueError, 'Git metadata does not belong'):
                cipd.require_writable_site(self.site)
            (self.site / '.aegis-android-sync-architecture').write_text('x64\n')
            with self.assertRaisesRegex(ValueError, 'Git metadata does not belong'):
                cipd.require_writable_site(self.site, desktop_output=True)


@unittest.skipUnless(sys.platform.startswith('linux') and os.geteuid() == 0,
                     'isolated Linux root fixture uses real administrator and developer UIDs')
class DesktopSiteRealUidTests(unittest.TestCase):
    def test_split_owner_build_apply_and_gtests_keep_the_site_lease(self):
        with tempfile.TemporaryDirectory(prefix='aegis-desktop-site-') as directory:
            root = Path(directory).resolve()
            root.chmod(0o755)
            developer, builder, shared_group = 24001, 24002, 24003
            site = root / 'site'
            site.mkdir()
            os.chown(site, 0, shared_group)
            site.chmod(0o2775)
            source = site / 'src'
            home = root / 'home'
            for path in (source, home):
                path.mkdir()
                os.chown(path, developer, developer)

            repo = Path(cipd.__file__).resolve().parents[4]
            drivers = root / 'driver'
            scripts = drivers / 'apps/browser/scripts'
            args = scripts.parent / 'args/aegis.gn'
            driver = drivers / 'scripts/dev/chromium_access_gtests.py'
            for target in (scripts / 'common.sh', scripts / 'build.sh', scripts / 'apply-patches.sh',
                           scripts / 'ci/android_cipd.py', driver):
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(repo / target.relative_to(drivers), target)
            args.parent.mkdir()
            args.touch()

            tools = root / 'bin'
            tools.mkdir()
            probe = tools / 'probe'
            probe.write_text('''#!/usr/bin/env python3
import fcntl, os, sys
from pathlib import Path
with (Path(os.environ['CHROMIUM_ROOT']) / '.aegis-cipd.lock').open('rb') as lock:
    try:
        fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        pass
    else:
        sys.exit('expected an exclusive Chromium site lease')
print('exclusive lease held')
''')
            probe.chmod(0o755)
            for tool in ('gn', 'autoninja'):
                (tools / tool).symlink_to(probe)

            pin = root / 'pin'
            series = root / 'series'
            series.touch()
            env = {'PATH': os.environ['PATH'], 'HOME': str(home), 'LC_ALL': 'C',
                   'CHROMIUM_ROOT': str(site), 'DEPOT_TOOLS_DIR': str(tools),
                   'AEGIS_COMMIT_FILE': str(pin), 'AEGIS_SERIES_FILE': str(series)}

            def run(*argv):
                return subprocess.run(argv, cwd=root, env=env, user=developer, group=developer,
                                      extra_groups=[shared_group], capture_output=True, timeout=20)

            def git(*argv):
                result = run('git', '-C', str(source), *argv)
                self.assertEqual(result.returncode, 0, result.stderr)
                return result.stdout

            git('init', '-q')
            git('-c', 'user.email=fixture@example.invalid', '-c', 'user.name=Fixture',
                '-c', 'commit.gpgSign=false', 'commit', '-qm', 'fixture', '--allow-empty')
            pin.write_bytes(git('rev-parse', 'HEAD'))

            build = ('bash', str(scripts / 'build.sh'))
            apply = ('bash', str(scripts / 'apply-patches.sh'))
            gtests = (sys.executable, '-IB', '-c', '''
import runpy, sys
from pathlib import Path
from unittest.mock import patch
driver = runpy.run_path(sys.argv[1])
def checkout(_options, src):
    lock = driver['acquire_lock'](src)
    try:
        print(driver['run_process']([sys.argv[2]]).stdout, end='')
    finally:
        lock.rmdir()
with patch.dict(driver['execute'].__globals__, execute_checkout=checkout):
    driver['execute'](None)
''', str(driver), str(probe))

            lock = site / '.aegis-cipd.lock'
            lock.touch()
            os.chown(lock, 0, shared_group)
            lock.chmod(0o660)
            for argv, receipt in ((build, b'exclusive lease held'), (apply, b'Checkout OK'),
                                  (gtests, b'exclusive lease held')):
                with self.subTest(command=argv[-1]):
                    inode = lock.stat().st_ino
                    result = run(*argv)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn(receipt, result.stdout)
                    self.assertEqual(lock.stat().st_ino, inode)
            lock.unlink()
            result = run(*build)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(lock.stat().st_uid, developer)
            mask = int(subprocess.check_output(['bash', '-c', 'umask'], text=True), 8)
            self.assertEqual(stat.S_IMODE(lock.stat().st_mode), 0o666 & ~mask)
            os.chown(lock, 0, shared_group)
            lock.chmod(0o660)

            # A split-account Android site must fail closed when registration is lost.
            site.chmod(0o2755)
            coordination = site / (cipd.COORDINATION_PREFIX + 'a' * 32)
            coordination.mkdir()
            os.chown(coordination, builder, shared_group)
            coordination.chmod(0o750)
            for argv in (build, apply, gtests):
                result = run(*argv)
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn(b'restore the protected Android site registration', result.stderr)

            registration = site / cipd.SITE_REGISTRATION
            registration.write_text(json.dumps({'schemaVersion': 1, 'siteId': 'a' * 32,
                                                 'syncUid': developer, 'buildUid': builder,
                                                 'coordinationInode': coordination.stat().st_ino,
                                                 'lockInode': lock.stat().st_ino}))
            registration.chmod(0o644)
            reservation = coordination / (cipd.RESERVATION_PREFIX + '41-active')
            reservation.touch()
            for argv in (build, apply, gtests):
                result = run(*argv)
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn(b'delivery run 41', result.stderr)


@unittest.skipUnless(sys.platform.startswith('linux') and os.geteuid() == 0,
                     'isolated Linux root fixture uses fork/setgid/setuid, no account provisioning')
class VerifiedSyncRealUidTests(unittest.TestCase):
    def test_verified_sync_registered_site_with_real_uids(self):
        with tempfile.TemporaryDirectory(prefix='aegis-verified-sync-') as directory:
            root = Path(directory).resolve()
            root.chmod(0o755)
            site = root / 'site'
            site.mkdir()
            site.chmod(0o1777)
            source = site / 'src'
            source.mkdir(mode=0o755)
            os.chown(source, 24001, 24001)
            lock = site / '.aegis-cipd.lock'
            lock.touch()
            os.chown(lock, 0, 24003)
            lock.chmod(0o660)
            coordination = site / (cipd.COORDINATION_PREFIX + 'ab' * 16)
            coordination.mkdir()
            os.chown(coordination, 24002, 24003)
            coordination.chmod(0o2750)
            registration = site / cipd.SITE_REGISTRATION
            record = {'schemaVersion': 1, 'siteId': 'ab' * 16, 'syncUid': 24001, 'buildUid': 24002,
                      'coordinationInode': coordination.stat().st_ino, 'lockInode': lock.stat().st_ino}
            registration.write_text(json.dumps(record))
            registration.chmod(0o644)
            config = site / '.gclient'
            original = "solutions = [{'name': 'src', 'url': 'https://chromium.googlesource.com/chromium/src.git'}]\n"

            def reset_config():
                # Avoid O_CREAT on an existing sync-owned file in the sticky site.
                flags = os.O_WRONLY | os.O_TRUNC | os.O_NOFOLLOW
                try:
                    fd = os.open(config, flags)
                except FileNotFoundError:
                    fd = os.open(config, flags | os.O_CREAT | os.O_EXCL, 0o640)
                with os.fdopen(fd, 'w', encoding='utf-8') as stream:
                    stream.write(original)
                    os.fchown(stream.fileno(), 24001, 24001)
                    os.fchmod(stream.fileno(), 0o640)

            reset_config()
            scripts = root / 'drivers/scripts'
            for path in (scripts.parent, scripts, scripts / 'ci', root / 'bin', root / 'control'):
                path.mkdir()
                path.chmod(0o755)
            os.chown(root / 'control', 24001, 24001)
            for relative in ('common.sh', 'enable-android-gclient.sh', 'ci/android_cipd.py'):
                target = scripts / relative
                shutil.copyfile(Path(cipd.__file__).resolve().parents[1] / relative, target)
                target.chmod(0o644)
            # A test interpreter pauses either immediately under the lease or
            # after staging chmod, immediately before the publication checks.
            hook = root / 'bin/python3'
            hook.write_text(f'#!{sys.executable}\n' + '''import os, sys, time
from pathlib import Path
if sys.argv[1:3] != ['-ISB', '-'] or len(sys.argv) != 7 or sys.argv[4] != '--verified-sync':
    os.execv(sys.executable, [sys.executable, *sys.argv[1:]])
phase = os.environ.get('TEST_REGISTRATION_PHASE')
def rendezvous():
    control = Path(os.environ['TEST_REGISTRATION_CONTROL'])
    (control / 'ready').touch()
    deadline = time.monotonic() + 15
    while not (control / 'release').exists():
        if time.monotonic() >= deadline:
            raise RuntimeError('administrator fault injection timed out')
        time.sleep(.01)
if phase == 'lease':
    rendezvous()
elif phase == 'publication':
    chmod = os.fchmod
    def staged_chmod(*args):
        chmod(*args)
        rendezvous()
    os.fchmod = staged_chmod
sys.argv = sys.argv[2:]
exec(compile(sys.stdin.read(), '<verified-sync>', 'exec'))
''')
            hook.chmod(0o755)
            env = {key: value for key, value in os.environ.items()
                   if not key.startswith('AEGIS_CHROMIUM_SITE_LOCK_')}
            env.update(CHROMIUM_ROOT=str(site), GCLIENT_FILE='.gclient', PYTHONDONTWRITEBYTECODE='1',
                       PATH=str(root / 'bin') + os.pathsep + os.environ['PATH'],
                       TEST_REGISTRATION_CONTROL=str(root / 'control'))

            def run_as(uid, *, phase=None, mutate=None, argv=None):
                def assume_uid():
                    os.setgroups([24003])
                    os.setgid(uid)
                    os.setuid(uid)
                for name in ('ready', 'release'):
                    (root / 'control' / name).unlink(missing_ok=True)
                child_env = {**env, 'TEST_REGISTRATION_PHASE': phase or ''}
                command = argv or ['bash', str(scripts / 'enable-android-gclient.sh'), '--verified-sync']
                with subprocess.Popen(command, cwd=root, env=child_env, preexec_fn=assume_uid,
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
                    try:
                        if mutate is not None:
                            deadline = time.monotonic() + 15
                            while not (root / 'control/ready').exists():
                                if child.poll() is not None or time.monotonic() >= deadline:
                                    child.kill()
                                    output, error = child.communicate()
                                    self.fail(f'fault boundary was not reached: {output!r} {error!r}')
                                time.sleep(.01)
                            mutate()
                            (root / 'control/release').touch()
                        output, error = child.communicate(timeout=30)
                        return subprocess.CompletedProcess(command, child.returncode, output, error)
                    finally:
                        if child.poll() is None:
                            child.kill()
                            child.communicate()

            def rejected(**kwargs):
                before, info = config.read_bytes(), config.stat()
                result = run_as(24001, **kwargs)
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertEqual(config.read_bytes(), before)
                self.assertEqual((config.stat().st_ino, config.stat().st_ctime_ns), (info.st_ino, info.st_ctime_ns))
                self.assertEqual(list(site.glob('.gclient.aegis-*')), [])

            result = run_as(24001)
            self.assertEqual(result.returncode, 0, result.stderr)
            values = {stmt.targets[0].id: ast.literal_eval(stmt.value) for stmt in ast.parse(config.read_bytes()).body}
            self.assertIn('android', values['target_os'])
            self.assertIn('src/third_party/wayland-protocols/gtk', values['solutions'][0]['custom_deps'])
            self.assertEqual((config.stat().st_uid, config.stat().st_gid, stat.S_IMODE(config.stat().st_mode)),
                             (24001, 24001, 0o640))
            reset_config()
            # The supported sticky-root layout also permits a builder-owned
            # lock. Linux protected_regular must not require policy changes.
            os.chown(lock, 24002, 24003)
            inode = lock.stat().st_ino
            result = run_as(24001)
            self.assertEqual(result.returncode, 0, result.stderr)
            lock_probe = '''import fcntl, os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from android_cipd import chromium_site_lock, site_lock_mode
site = Path(sys.argv[2])
write_access = sys.argv[3] == 'write'
policy = int(Path('/proc/sys/fs/protected_regular').read_text())
if policy and write_access:
    try: fd = os.open(site / '.aegis-cipd.lock', os.O_CREAT | os.O_RDWR, 0o666)
    except PermissionError: pass
    else:
        os.close(fd)
        raise AssertionError('sticky-root fixture did not exercise protected_regular')
for exclusive in (False, True):
    with chromium_site_lock(site, exclusive=exclusive, inspect_git=False) as fd:
        assert site_lock_mode(site, fd) == ('exclusive' if exclusive else 'shared')
        assert fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE == (
            os.O_RDWR if exclusive and write_access else os.O_RDONLY)
'''
            for lock_mode, permission in ((0o660, 'write'), (0o640, 'read')):
                lock.chmod(lock_mode)
                for mode in ('shared', 'exclusive'):
                    expected = os.O_RDWR if mode == 'exclusive' and permission == 'write' else os.O_RDONLY
                    result = run_as(24001, argv=['bash', '-c',
                        'source "$1" && lock_chromium_cipd_site "$2" false && '
                        'python3 -ISB -c \'import fcntl, os, sys; '
                        'assert fcntl.fcntl(8, fcntl.F_GETFL) & os.O_ACCMODE == int(sys.argv[1])\' "$3"',
                        'fixture', str(scripts / 'common.sh'), mode, str(expected)])
                    self.assertEqual(result.returncode, 0, result.stderr)
                result = run_as(24001, argv=[sys.executable, '-B', '-c', lock_probe,
                                            str(scripts / 'ci'), str(site), permission])
                self.assertEqual(result.returncode, 0, result.stderr)
                info = lock.stat()
                self.assertEqual((info.st_ino, info.st_uid, stat.S_IMODE(info.st_mode)), (inode, 24002, lock_mode))
            lock.chmod(0o660)
            reset_config()
            before, info = config.read_bytes(), config.stat()
            denied = run_as(24002)
            self.assertNotEqual(denied.returncode, 0)
            self.assertIn(b'registered sync UID', denied.stderr)
            # Real DAC also refuses a direct write and sticky-root replacement.
            direct = '''import os, sys
from pathlib import Path
config = Path(sys.argv[1])
try: config.write_text('builder overwrite')
except PermissionError: pass
else: raise AssertionError('builder wrote sync config')
temporary = config.with_name('builder-replacement')
temporary.write_text('builder replacement')
try:
    try: os.replace(temporary, config)
    except PermissionError: pass
    else: raise AssertionError('builder replaced sync config')
finally: temporary.unlink(missing_ok=True)
'''
            denied = run_as(24002, argv=[sys.executable, '-B', '-c', direct, str(config)])
            self.assertEqual(denied.returncode, 0, denied.stderr)
            self.assertEqual(config.read_bytes(), before)
            self.assertEqual((config.stat().st_ino, config.stat().st_ctime_ns), (info.st_ino, info.st_ctime_ns))
            for mode in (0o660, 0o646):
                with self.subTest(config_mode=oct(mode)):
                    config.chmod(mode)
                    rejected()
            config.chmod(0o640)
            shared = site / 'shared-config'
            os.link(config, shared)
            rejected()
            shared.unlink()
            for path in (coordination, lock):
                with self.subTest(replaced=path.name):
                    saved = path.rename(root / 'saved-state')
                    try:
                        if path == coordination:
                            path.mkdir(mode=0o750)
                            os.chown(path, 24002, 24003)
                        else:
                            path.touch(mode=0o660)
                            os.chown(path, 0, 24003)
                        rejected()
                    finally:
                        path.rmdir() if path.is_dir() else path.unlink()
                        saved.rename(path)
            # Administrator faults are injected after preflight, both under the
            # lease and just before atomic publication. Identical JSON on a new
            # registration inode must also be rejected during this invocation.
            for phase in ('lease', 'publication'):
                for fault in ('missing', 'invalid', 'replaced'):
                    with self.subTest(phase=phase, registration=fault):
                        saved = root / 'saved-registration'
                        def mutate():
                            registration.rename(saved)
                            if fault != 'missing':
                                registration.write_text('{}' if fault == 'invalid' else saved.read_text())
                                registration.chmod(0o644)
                        try:
                            rejected(phase=phase, mutate=mutate)
                        finally:
                            if saved.exists():
                                registration.unlink(missing_ok=True)
                                saved.rename(registration)


class NestedCipdInstallationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.site = root / 'site'
        self.archives = root / 'archives'
        self.staging = root / 'staging'
        self.archives.mkdir()
        self.staging.mkdir()
        self.parent = 'src/tools'
        self.child = self.parent + '/support'
        self.disjoint = 'src/other'
        for subdir, name, data in (
            (self.parent, 'tool.txt', b'parent payload'),
            (self.child, 'runtime.txt', b'child payload'),
            (self.disjoint, 'data.txt', b'disjoint payload'),
        ):
            directory = self.site / subdir
            directory.mkdir(parents=True, exist_ok=True)
            path = directory / name
            path.write_bytes(data)
            path.chmod(0o444)
        self.required = {
            self.child: [self.make_archive(self.child, 'example/support', 'runtime.txt')],
            self.disjoint: [self.make_archive(self.disjoint, 'example/other', 'data.txt')],
            self.parent: [self.make_archive(self.parent, 'example/tool', 'tool.txt')],
        }
        self.registrations = {subdir: [{'pin': pin} for pin in pins] for subdir, pins in self.required.items()}

    def make_archive(self, subdir, package, *names):
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, 'w') as contents:
            contents.writestr('.cipdpkg/manifest.json', json.dumps({'package_name': package}))
            for name in names:
                item = zipfile.ZipInfo(name)
                item.external_attr = (stat.S_IFREG | 0o444) << 16
                contents.writestr(item, (self.site / subdir / name).read_bytes())
        data = archive.getvalue()
        identity = base64.urlsafe_b64encode(hashlib.sha256(data).digest() + b'\x02').decode()
        (self.archives / (identity + '.cipd')).write_bytes(data)
        return {'package': package, 'instance_id': identity, 'version': identity}

    def verify(self):
        reserve = 0 if hasattr(os, 'statvfs') else None

        def inventory(argv, output, actual_reserve):
            self.assertEqual(argv, ['fixture-cipd', 'installed', '-root', str(self.site), '-json-output', str(output)])
            self.assertEqual(actual_reserve, reserve)
            output.write_text(json.dumps({'result': self.registrations}))

        with (patch.object(cipd, 'checked_source_head', return_value='fixture-head'),
              patch.object(cipd, 'run_staging_tool', side_effect=inventory)):
            return cipd.verify_installation(self.site / 'src', self.site, 'apk', 'fixture-base', 'fixture-head',
                                            {'depsBlob': 'fixture-deps'}, self.required, self.archives,
                                            'fixture-git', 'fixture-cipd', self.staging, reserve=reserve)

    def test_nested_and_disjoint_archives_stage_and_verify_together(self):
        receipt = self.verify()
        self.assertEqual([(row['directory'], row['files']) for row in receipt['packages']],
                         [(subdir, 1) for subdir in sorted(self.required)])
        self.assertEqual((self.staging / self.parent / 'tool.txt').read_bytes(), b'parent payload')
        self.assertEqual((self.staging / self.child / 'runtime.txt').read_bytes(), b'child payload')
        self.assertEqual((self.staging / self.disjoint / 'data.txt').read_bytes(), b'disjoint payload')

    def test_nested_inventory_rejects_unowned_installed_entries(self):
        (self.site / self.child / 'unowned').mkdir()
        with self.assertRaisesRegex(ValueError, 'Unexpected installed package inventory'):
            self.verify()

    def test_nested_archive_requires_child_registration(self):
        del self.registrations[self.child]
        with self.assertRaisesRegex(ValueError, 'Installed CIPD instances differ'):
            self.verify()

    @unittest.skipUnless(os.name == 'posix', 'POSIX symlinks')
    def test_nested_inventory_rejects_aliased_child_directory(self):
        child = self.site / self.child
        moved = child.with_name('moved')
        child.rename(moved)
        child.symlink_to(moved.name, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, 'Invalid CIPD installation directory'):
            self.verify()

    def test_nested_archive_rejects_modified_child_bytes(self):
        path = self.site / self.child / 'runtime.txt'
        path.chmod(0o644)
        path.write_bytes(b'other payload')
        path.chmod(0o444)
        with self.assertRaisesRegex(ValueError, 'Installed package bytes differ'):
            self.verify()

    def test_nested_archives_reject_duplicate_payload_ownership(self):
        pin = self.make_archive(self.parent, 'example/tool', 'tool.txt', 'support/runtime.txt')
        self.required[self.parent] = [pin]
        self.registrations[self.parent] = [{'pin': pin}]
        with self.assertRaises(FileExistsError) as error:
            self.verify()
        self.assertEqual(Path(error.exception.filename), self.staging / self.child / 'runtime.txt')


@unittest.skipUnless(os.name == 'posix', 'POSIX hook mode and symlink metadata')
class GitHooksMetadataTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.site = Path(temp.name).resolve()
        self.source = self.site / 'src'
        self.source.mkdir()
        git_env = {name: value for name, value in os.environ.items() if not name.startswith('GIT_')}
        git_env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1', GIT_ALLOW_PROTOCOL='')
        environment = patch.dict(os.environ, git_env, clear=True)
        environment.start()
        self.addCleanup(environment.stop)
        self.git('init', '--quiet', '--template=')
        self.hooks = self.source / '.git/hooks'
        self.hooks.mkdir()

    def git(self, *args):
        return cipd.run_tool(['git', '-C', str(self.source), *args])

    def fixture(self, name, mode):
        path = self.hooks / name
        path.write_text('placeholder\n')
        path.chmod(mode)

    def check_repository(self):
        cipd.require_sync_repository(self.site, self.source)

    def test_inactive_hook_and_executable_non_hook_files_are_allowed(self):
        self.fixture('pre-commit', 0o644)
        self.fixture('README', 0o755)
        self.fixture('pre-commit.sample', 0o755)
        self.check_repository()

    def test_executable_builtin_hooks_are_rejected(self):
        for name in ('pre-commit', 'reference-transaction'):
            with self.subTest(name=name):
                self.fixture(name, 0o654)
                with self.assertRaisesRegex(ValueError, 'Executable Git hooks'):
                    self.check_repository()
                (self.hooks / name).unlink()

    def test_explicit_devnull_disables_default_hooks_but_keeps_config_checks(self):
        self.fixture('pre-commit', 0o755)
        self.git('config', '--local', 'core.hooksPath', os.devnull)
        self.check_repository()
        for key, value in (('core.editor', 'placeholder'),
                           ('hook.fixture.command', 'placeholder'),
                           ('core.hooksPath', 'custom-hooks')):
            with self.subTest(key=key):
                self.git('config', '--local', '--add', key, value)
                try:
                    with self.assertRaisesRegex(ValueError, 'Executable Git configuration'):
                        self.check_repository()
                finally:
                    self.git('config', '--local', '--unset', key, '^' + value + '$')

    def test_worktree_config_cannot_hide_a_custom_hooks_path(self):
        self.fixture('pre-commit', 0o755)
        self.git('config', '--local', 'extensions.worktreeConfig', 'true')
        self.git('config', '--worktree', 'core.hooksPath', os.devnull)
        self.check_repository()
        self.git('config', '--worktree', 'core.hooksPath', 'custom-hooks')
        with self.assertRaisesRegex(ValueError, 'Executable Git configuration'):
            self.check_repository()

    def test_inherited_command_config_cannot_hide_hooks_or_override_repo_devnull(self):
        self.fixture('pre-commit', 0o755)
        with patch.dict(os.environ, {'GIT_CONFIG_COUNT': '1', 'GIT_CONFIG_KEY_0': 'core.hooksPath',
                                     'GIT_CONFIG_VALUE_0': os.devnull}):
            with self.assertRaisesRegex(ValueError, 'Executable Git hooks'):
                self.check_repository()
        self.git('config', '--local', 'core.hooksPath', os.devnull)
        with patch.dict(os.environ, {'GIT_CONFIG_PARAMETERS': "'core.hooksPath=custom-hooks'"}):
            with self.assertRaisesRegex(ValueError, 'Executable Git configuration'):
                self.check_repository()

    def test_hooks_directory_symlink_is_rejected_with_hooks_disabled(self):
        outside = self.site / 'other-hooks'
        outside.mkdir()
        self.hooks.rmdir()
        self.hooks.symlink_to(outside, target_is_directory=True)
        self.git('config', '--local', 'core.hooksPath', os.devnull)
        with self.assertRaisesRegex(ValueError, 'Executable Git hooks'):
            self.check_repository()

    def test_symlinked_builtin_hook_is_rejected(self):
        outside = self.site / 'placeholder'
        outside.write_text('placeholder\n')
        outside.chmod(0o755)
        (self.hooks / 'pre-commit').symlink_to(outside)
        with self.assertRaisesRegex(ValueError, 'Executable Git hooks'):
            self.check_repository()


class AndroidCipdTests(unittest.TestCase):
    _template_dir = None
    _template_site = None
    _template_pin = None
    _template_commit_id = None

    @classmethod
    def tearDownClass(cls):
        try:
            if cls._template_dir is not None:
                cls._cleanup_temp(cls._template_dir)
                cls._template_dir = None
                cls._template_site = None
                cls._template_pin = None
                cls._template_commit_id = None
        finally:
            super().tearDownClass()

    @staticmethod
    def _cleanup_temp(temp):
        for attempt in range(3):
            try:
                temp.cleanup()
                return
            except OSError:
                if attempt == 2 or not Path(temp.name).exists():
                    if Path(temp.name).exists():
                        raise
                    return
                time.sleep(0.05)

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(self._cleanup_temp, temp)
        self.site = Path(temp.name).resolve()
        job = tempfile.TemporaryDirectory()
        self.addCleanup(self._cleanup_temp, job)
        self.job = Path(job.name).resolve()
        self.subdir = cipd.BUNDLETOOLS
        cls = type(self)
        if cls._template_site is None:
            cls._template_dir = tempfile.TemporaryDirectory(prefix='aegis-cipd-template-')
            template_site = Path(cls._template_dir.name).resolve() / 'site'
            template_site.mkdir(mode=0o700)
            self.site = template_site
            (self.site / '.aegis-cipd.lock').touch()
            self.directory = self.site / self.subdir
            self.directory.mkdir(parents=True)
            self.payload = self.directory / 'bundletool.jar'
            self.payload.write_bytes(b'fixed jar')
            self.source = self.site / 'src'
            self.deps = self.source / 'DEPS'
            self.git('init', '-q')
            (self.source / '.git/info/exclude').write_text('/third_party/\n')
            self.pins = self.site / 'pins.json'
            self.inputs = self.site / 'build-inputs.json'
            self.pin = self.make_archive('chromium/third_party/android_build_tools/bundletool',
                                         self.payload, 0o444)
            self.packages = [self.pin]
            self.write_pins()
            cls._template_site = template_site
            cls._template_pin = dict(self.pin)
            cls._template_commit_id = self.commit_id
            self.site = Path(temp.name).resolve()
        shutil.copytree(cls._template_site, self.site, symlinks=True, dirs_exist_ok=True)
        self.directory = self.site / self.subdir
        self.payload = self.directory / 'bundletool.jar'
        self.source = self.site / 'src'
        self.deps = self.source / 'DEPS'
        self.pins = self.site / 'pins.json'
        self.inputs = self.site / 'build-inputs.json'
        self.pin = dict(cls._template_pin)
        self.archive = self.site / (self.pin['instance_id'] + '.cipd')
        self.packages = [self.pin]
        self.registrations = {self.subdir: [{'pin': self.pin}]}
        self.commit_id = cls._template_commit_id

    def git(self, *args):
        return cipd.run_tool(['git', '-c', 'gc.auto=0', '-C', str(self.source), *args]).strip()

    def commit(self):
        self.git('-c', 'user.email=test@example.invalid', '-c', 'user.name=Test',
                 '-c', 'commit.gpgSign=false', 'commit', '-qm', 'fixture')

    def write_pins(self):
        selectors = [{'package': row['package'], 'version': row['instance_id']} for row in self.packages]
        declarations = {self.subdir: {'dep_type': 'cipd', 'packages': selectors}}
        self.deps.write_text('deps = ' + repr(declarations))
        self.git('add', 'DEPS')
        self.commit()
        self.commit_id = self.git('rev-parse', 'HEAD')
        self.inputs.write_text(json.dumps({self.subdir: [pin['package'] for pin in self.packages]}))
        self.pins.write_text(json.dumps({'chromiumCommit': self.commit_id, 'depsBlob': self.git('rev-parse', 'HEAD:DEPS'),
                                        'packages': {self.subdir: [dict(pin, version=pin['instance_id']) for pin in self.packages]}}))

    def make_archive(self, package, payload, mode, *, version_file=None, link=None, member=None):
        archive = self.site / 'reference.cipd'
        manifest = {'package_name': package}
        if version_file:
            manifest['version_file'] = version_file
        with zipfile.ZipFile(archive, 'w') as z:
            item = zipfile.ZipInfo(member or payload.name)
            item.external_attr = (stat.S_IFREG | mode) << 16
            z.writestr(item, payload.read_bytes())
            if link is not None:
                item = zipfile.ZipInfo('alias')
                item.external_attr = (stat.S_IFLNK | 0o777) << 16
                z.writestr(item, link)
            z.writestr('.cipdpkg/manifest.json', json.dumps(manifest))
        instance = base64.urlsafe_b64encode(hashlib.sha256(archive.read_bytes()).digest() + b'\x02').decode()
        archive.rename(self.site / (instance + '.cipd'))
        if version_file:
            version = self.directory / version_file
            version.parent.mkdir(exist_ok=True)
            version.write_text(json.dumps({'package_name': package, 'instance_id': instance}))
        if os.name == 'posix':
            payload.chmod(0o555 if mode & stat.S_IXUSR else 0o444)
            if version_file:
                version.chmod(0o444)
        return {'package': package, 'instance_id': instance}

    @staticmethod
    def replace_bytes(path, data):
        # Replace the deployed read-only inode, as a package repair would.
        mode = stat.S_IMODE(path.stat().st_mode)
        new_file = path.with_suffix('.new')
        new_file.write_bytes(data)
        new_file.chmod(mode)
        new_file.replace(path)

    def verify(self, *, site_root=None, expected_head=None):
        run = cipd.run_tool
        client = self.site / 'provisioned-cipd'
        client.touch()
        client.chmod(0o700)

        def tool(argv, **kwargs):
            if argv[0] == 'git':
                if argv[1] == '--no-replace-objects':
                    self.assertEqual(kwargs['env']['GIT_NO_LAZY_FETCH'], '1')
                    self.assertEqual(kwargs['env']['GIT_OPTIONAL_LOCKS'], '0')
                return run(argv, **kwargs)
            self.assertEqual(argv[:4], [str(client), 'installed', '-root', str(self.site)])
            Path(argv[-1]).write_text(json.dumps({'result': self.registrations}))

        with (patch.object(cipd, 'PINS', self.pins), patch.object(cipd, 'BUILD_INPUTS', self.inputs),
              patch.object(cipd, 'run_tool', side_effect=tool),
              patch.object(cipd.shutil, 'which', side_effect=lambda name: 'git' if name == 'git' else None),
              patch.dict(os.environ, {'CUSTOM_CIPD_CLIENT': str(client)})):
            return cipd.verify(self.source, 'aab', self.commit_id, archives=self.site, site_root=site_root,
                               expected_head=expected_head or self.commit_id, snapshot_parent=self.job)

    def test_registered_tool_must_match_the_reference_bytes(self):
        receipt = self.verify()
        self.assertEqual(receipt['receiptKind'], 'tool-inventory')
        self.assertNotIn('v8Tree', receipt)
        self.assertNotIn('buildInputsSha256', receipt)
        self.assertEqual(receipt['sourceHead'], self.commit_id)
        self.assertEqual(receipt['packages'][0]['files'], 1)
        self.assertEqual(receipt['packages'][0]['instance'], self.pin['instance_id'])
        self.replace_bytes(self.payload, b'other jar')
        with self.assertRaisesRegex(ValueError, 'bytes differ'):
            self.verify()
        self.replace_bytes(self.payload, b'fixed jar')
        self.registrations.clear()
        with self.assertRaisesRegex(ValueError, 'instances differ'):
            self.verify()

    def install_dawn_go_fixture(self):
        dawn = self.site / cipd.DAWN
        dawn.mkdir()
        deps = dawn / 'DEPS'
        declarations = {}
        inputs = json.loads(self.inputs.read_text())
        pins = json.loads(self.pins.read_text())
        record = self.site / 'resolved-versions.txt'
        versions = []
        mode = 0o555 if os.name == 'posix' else 0o444
        for path in sorted(cipd.DAWN_GO_DIRECTORIES):
            arch = Path(path).name
            package = f'infra/3pp/tools/go/{arch}'
            executable = self.site / path / 'bin/go'
            executable.parent.mkdir(parents=True)
            executable.write_bytes(arch.encode())
            pin = self.make_archive(package, executable, mode, member='bin/go')
            self.registrations[path] = [{'pin': pin}]
            inputs[path] = [package]
            pins['packages'][path] = [dict(pin, version='version:3@1.26.6')]
            versions.extend((package, 'version:3@1.26.6', pin['instance_id']))
            declarations[path.removeprefix(cipd.DAWN + '/')] = (
                "{'dep_type': 'cipd', 'packages': ["
                f"{{'package': {package!r}, 'version': Var('go_version')}}]}}")
        entries = ',\n'.join(f'{key!r}: {value}' for key, value in declarations.items())
        deps.write_text(f"use_relative_paths = True\nvars = {{'go_version': 'version:3@1.26.6'}}\n"
                        f'deps = {{\n{entries}\n}}\n', newline='\n')

        def git_dawn(*args):
            return cipd.run_tool(['git', '-c', 'gc.auto=0', '-C', str(dawn), *args]).strip()

        git_dawn('init', '-q')
        git_dawn('add', 'DEPS')
        git_dawn('-c', 'user.name=Fixture', '-c', 'user.email=test@example.invalid',
                 '-c', 'commit.gpgSign=false', 'commit', '-qm', 'Dawn fixture')
        revision = git_dawn('rev-parse', 'HEAD')
        top = ast.literal_eval(ast.parse(self.deps.read_bytes()).body[0].value)
        top[cipd.DAWN] = 'https://dawn.googlesource.com/dawn.git@' + revision
        self.deps.write_text(f'deps = {top!r}\nrecursedeps = [{cipd.DAWN!r}]\n', newline='\n')
        self.git('add', 'DEPS')
        self.git('update-index', '--add', '--cacheinfo', f'160000,{revision},third_party/dawn')
        self.commit()
        self.commit_id = self.git('rev-parse', 'HEAD')
        record.write_text('\n'.join(versions) + '\n')
        pins.update(chromiumCommit=self.commit_id, depsBlob=self.git('rev-parse', 'HEAD:DEPS'),
                    dawn={'revision': revision, 'depsBlob': git_dawn('rev-parse', 'HEAD:DEPS')},
                    resolvedVersionsSha256=hashlib.sha256(record.read_bytes()).hexdigest())
        self.inputs.write_text(json.dumps(inputs))
        self.pins.write_text(json.dumps(pins))
        return dawn, pins

    def test_recursive_dawn_go_stages_both_architectures_without_v8(self):
        self.install_dawn_go_fixture()
        receipt = self.verify()
        self.assertFalse((self.source / 'v8').exists())
        self.assertEqual(receipt['receiptKind'], 'tool-inventory')
        self.assertNotIn('v8Tree', receipt)
        rows = {row['directory']: row for row in receipt['packages']}
        for directory in sorted(cipd.DAWN_GO_DIRECTORIES):
            with self.subTest(directory=directory):
                staged = Path(receipt['toolRoot']) / directory / 'bin/go'
                self.assertEqual(staged.read_bytes(), Path(directory).name.encode())
                if os.name == 'posix':
                    self.assertTrue(os.access(staged, os.X_OK))
                self.assertEqual(rows[directory]['instance'], self.registrations[directory][0]['pin']['instance_id'])
                registration = self.registrations.pop(directory)
                try:
                    with self.assertRaisesRegex(ValueError, 'instances differ'):
                        self.verify()
                finally:
                    self.registrations[directory] = registration
        self.assertEqual(list(self.job.iterdir()), [Path(receipt['toolRoot'])])

    def test_recursive_dawn_go_rejects_unpinned_gitlinks_deps_and_selectors(self):
        dawn, pins = self.install_dawn_go_fixture()
        dawn_git = cipd.source_query(dawn, 'git')
        deps = dawn / 'DEPS'
        original = deps.read_bytes()
        deps.write_bytes(original + b'\n# drift\n')
        with self.assertRaisesRegex(ValueError, 'Dawn DEPS differs'):
            self.verify()
        deps.write_bytes(original)
        original_head = dawn_git('rev-parse', 'HEAD')
        git = ['git', '-C', str(dawn)]
        cipd.run_tool([*git, '-c', 'user.name=Fixture', '-c', 'user.email=test@example.invalid',
                       '-c', 'commit.gpgSign=false', 'commit', '--allow-empty', '-qm', 'unadmitted Dawn'])
        with self.assertRaisesRegex(ValueError, 'Dawn HEAD differs'):
            self.verify()
        cipd.run_tool([*git, 'reset', '--soft', original_head])
        wrong_selector = sorted(cipd.DAWN_GO_DIRECTORIES)[0]
        pins['packages'][wrong_selector][0]['version'] = 'version:3@1.26.5'
        self.pins.write_text(json.dumps(pins))
        with self.assertRaisesRegex(ValueError, 'selectors differ from Dawn DEPS'):
            self.verify()
        pins['packages'][wrong_selector][0]['version'] = 'version:3@1.26.6'
        self.pins.write_text(json.dumps(pins))
        self.git('update-index', '--cacheinfo', f'160000,{self.commit_id},third_party/dawn')
        self.commit()
        with self.assertRaisesRegex(ValueError, 'Dawn gitlink differs'):
            self.verify(expected_head=self.git('rev-parse', 'HEAD'))
        self.assertEqual(list(self.job.iterdir()), [])

    def test_dawn_pin_requires_chromium_recursion_and_both_linux_packages(self):
        _, pins = self.install_dawn_go_fixture()
        top = self.deps.read_text()
        for contents in (top.split('recursedeps')[0], top.replace(pins['dawn']['revision'], 'f' * 40)):
            with self.subTest(contents=contents), self.assertRaisesRegex(ValueError, 'pin and recurse into'):
                cipd.check_deps_selectors(contents, {}, dawn_revision=pins['dawn']['revision'])

        for directory in sorted(cipd.DAWN_GO_DIRECTORIES):
            with self.subTest(directory=directory), patch.object(cipd, 'PINS', self.pins):
                incomplete = {**pins, 'packages': {path: rows for path, rows in pins['packages'].items()
                                                  if path != directory}}
                self.pins.write_text(json.dumps(incomplete))
                with self.assertRaisesRegex(ValueError, 'require both Dawn Linux Go packages'):
                    cipd.read_package_pins(self.commit_id)

    @unittest.skipUnless(os.name == 'posix', 'POSIX site locking')
    def test_tool_verification_uses_a_lock_provisioned_by_the_sync_account(self):
        lock = self.site / '.aegis-cipd.lock'
        lock.unlink()
        with self.assertRaisesRegex(ValueError, 'sync account provision'):
            self.verify()
        self.assertFalse(lock.exists())
        self.assertEqual(list(self.job.iterdir()), [])
        lock.touch()
        lock.chmod(0o444)
        self.assertEqual(self.verify()['receiptKind'], 'tool-inventory')

    def test_offline_verification_requires_provisioned_client_before_network_or_tool_io(self):
        with (patch.dict(os.environ, {'CUSTOM_CIPD_CLIENT': 'cipd-on-PATH'}),
              patch.object(cipd, 'PINS', self.pins), patch.object(cipd, 'run_tool') as tool):
            with self.assertRaisesRegex(ValueError, 'CUSTOM_CIPD_CLIENT'):
                cipd.verify(self.source, 'aab', self.commit_id, expected_head=self.commit_id,
                            archives=self.site, snapshot_parent=self.job)
            tool.assert_not_called()
        self.assertEqual(list(self.job.iterdir()), [])

    def test_source_queries_override_checkout_hook_configuration(self):
        self.git('config', 'core.hooksPath', str(self.site / 'hooks'))
        self.git('config', 'core.fsmonitor', str(self.site / 'fsmonitor'))
        query = cipd.source_query(self.source, 'git')
        self.assertEqual(query('config', '--get', 'core.hooksPath'), os.devnull)
        self.assertEqual(query('config', '--get', 'core.fsmonitor'), 'false')

    def test_source_verification_uses_original_commit_parents(self):
        (self.source / 'patch').touch()
        self.git('add', '--', 'patch')
        self.commit()
        head = self.git('rev-parse', 'HEAD')
        grafts = self.source / '.git/info/grafts'
        grafts.write_text(head + '\n')
        self.assertEqual(self.verify(expected_head=head)['sourceHead'], head)

    def test_source_verification_head_is_required_after_sync(self):
        (self.source / 'patch').touch()
        self.git('add', 'patch')
        self.commit()
        patched = self.git('rev-parse', 'HEAD')
        self.git('checkout', '--quiet', self.commit_id)
        with self.assertRaisesRegex(ValueError, 'HEAD differs from the source verification'):
            self.verify(expected_head=patched)
        self.assertEqual(list(self.job.iterdir()), [])

    @unittest.skipUnless(os.name == 'posix', 'POSIX directory ownership')
    def test_private_job_requires_protected_ancestor_directories(self):
        shared = self.job / 'shared'
        self.job = shared / 'private'
        self.job.mkdir(parents=True, mode=0o700)
        shared.chmod(0o770)
        with self.assertRaisesRegex(ValueError, 'Untrusted tool snapshot directory'):
            self.verify()
        shared.chmod(0o1777)
        self.assertTrue(Path(self.verify()['toolRoot']).is_dir())

    @unittest.skipUnless(os.name == 'posix', 'Linux mount views')
    def test_snapshot_through_an_alias_of_a_nested_checkout_directory_is_refused(self):
        # Model a bind of a checkout subdirectory. The registered path exposes
        # the same directory inode and the job path has no lexical site ancestor.
        nested = self.source / 'private job'
        nested.symlink_to(self.job, target_is_directory=True)
        device = self.job.stat().st_dev
        dev = f'{os.major(device)}:{os.minor(device)}'.encode()
        mounts = [(dev, Path('/'), Path('/')), (dev, nested, self.job)]
        with (patch.object(sys, 'platform', 'linux'), patch.object(cipd, 'require_unmounted_source'),
              patch.object(cipd, 'linux_mounts', return_value=mounts),
              self.assertRaisesRegex(ValueError, 'outside the Chromium installation')):
            self.verify(site_root=self.site)
        self.assertEqual(list(self.job.iterdir()), [])

    def test_registered_site_cannot_lend_registrations_to_a_separate_checkout(self):
        original = self.source
        with tempfile.TemporaryDirectory() as temp:
            self.source = shutil.copytree(original, Path(temp).resolve() / 'foreign')
            self.assertEqual(self.git('rev-parse', 'HEAD'), self.commit_id)
            self.assertEqual((self.source / self.payload.relative_to(original)).read_bytes(), self.payload.read_bytes())
            with self.assertRaisesRegex(ValueError, 'does not name the registered CIPD source'):
                self.verify(site_root=self.site)
            self.assertEqual(list(self.job.iterdir()), [])

    @unittest.skipUnless(os.name == 'posix', 'POSIX directory identity')
    def test_writer_checks_v8_and_each_configured_solution(self):
        v8 = self.source / 'v8'
        (self.site / 'second/nested').mkdir(parents=True)
        with (patch.object(cipd.sys, 'platform', 'linux'), patch.object(cipd, 'linux_mounts', return_value=[])):
            cipd.require_writable_site(self.site)
            cipd.require_sync_solutions(self.site, ['src', 'second/nested', 'cold/new'])
            v8.mkdir(exist_ok=True)
            with patch.object(cipd, 'require_owned_mount', wraps=cipd.require_owned_mount) as ownership:
                cipd.require_writable_site(self.site)
                self.assertIn(v8, [call.args[0] for call in ownership.call_args_list])
                cipd.require_sync_solutions(self.site, ['src', 'second/nested'])
                self.assertIn(self.site / 'second/nested', [call.args[0] for call in ownership.call_args_list])
            v8.rename(self.site / 'owned-v8')
            v8.symlink_to(self.site / 'owned-v8', target_is_directory=True)
            with self.assertRaisesRegex(ValueError, 'physical directory'):
                cipd.require_writable_site(self.site)

    @unittest.skipUnless(os.name == 'posix', 'Linux mount ownership')
    def test_first_sync_checks_nested_mounts_before_deps_or_entries_exist(self):
        solution = self.site / 'new-solution'
        package = solution / 'third_party/new-package'
        package.mkdir(parents=True)
        payload = package / 'new-tool'
        payload.touch()
        device = package.stat().st_dev
        dev = f'{os.major(device)}:{os.minor(device)}'.encode()
        self.assertFalse((self.site / '.gclient_entries').exists())
        for target in (package, payload):
            other = self.job / target.name
            other.symlink_to(target, target_is_directory=target.is_dir())
            mounts = [(dev, Path('/'), Path('/')), (dev, other, target)]
            with (self.subTest(target=target.name), patch.object(sys, 'platform', 'linux'),
                  patch.object(cipd, 'linux_mounts', return_value=mounts)):
                cipd.require_sync_solutions(self.site, ['src'])
                with self.assertRaisesRegex(ValueError, 'mounted from outside'):
                    cipd.require_sync_solutions(self.site, ['src', solution.name])
            # A dedicated filesystem without a second owning directory is valid.
            with (patch.object(sys, 'platform', 'linux'),
                  patch.object(cipd, 'linux_mounts', return_value=[(dev, Path('/'), target)])):
                cipd.require_sync_solutions(self.site, [solution.name])

    @unittest.skipUnless(os.name == 'posix', 'Linux checkout ownership')
    def test_rotation_validates_the_prepared_v8_view(self):
        incoming = self.site / 'src.next'
        incoming.mkdir()
        v8 = incoming / 'v8'
        v8.symlink_to(self.job, target_is_directory=True)
        with patch.object(sys, 'platform', 'linux'), patch.object(cipd, 'linux_mounts', return_value=[]):
            with self.assertRaisesRegex(ValueError, 'physical directory'):
                cipd.require_writable_site(self.site, checkout=incoming.name)
            v8.unlink()
            v8.mkdir()
            cipd.require_writable_site(self.site, checkout=incoming.name)
        foreign = self.job / 'foreign-v8'
        foreign.symlink_to(v8, target_is_directory=True)
        device = v8.stat().st_dev
        dev = f'{os.major(device)}:{os.minor(device)}'.encode()
        with (patch.object(sys, 'platform', 'linux'),
              patch.object(cipd, 'linux_mounts', return_value=[(dev, Path('/'), Path('/')), (dev, foreign, v8)]),
              self.assertRaisesRegex(ValueError, 'V8 checkout is mounted from outside')):
            cipd.require_writable_site(self.site, checkout=incoming.name)

    @unittest.skipUnless(os.name == 'posix', 'Linux mount ownership')
    def test_writer_checks_the_active_build_output_and_nested_mounts(self):
        out = self.source / 'out'
        build = out / 'AegisAndroid'
        build.mkdir(parents=True)
        args = build / 'args.gn'
        args.touch()
        device = out.stat().st_dev
        dev = f'{os.major(device)}:{os.minor(device)}'.encode()
        chrome = self.source / 'chrome'
        chrome.mkdir()
        source_file = chrome / 'build.gn'
        source_file.touch()
        for target in (out, build, args, chrome, source_file):
            foreign = self.job / target.name
            foreign.symlink_to(target, target_is_directory=target.is_dir())
            mounts = [(dev, Path('/'), Path('/')), (dev, foreign, target)]
            with (self.subTest(target=target.name), patch.object(sys, 'platform', 'linux'),
                  patch.object(cipd, 'linux_mounts', return_value=mounts),
                  self.assertRaisesRegex(ValueError, 'mounted from outside')):
                cipd.require_writable_site(self.site)
        with (patch.object(sys, 'platform', 'linux'),
              patch.object(cipd, 'linux_mounts', return_value=[(dev, Path('/'), out)])):
            cipd.require_writable_site(self.site)

    @unittest.skipUnless(os.name == 'posix', 'Linux mount ownership')
    def test_subtree_mount_needs_its_original_parent_in_view(self):
        out = self.source / 'out'
        out.mkdir()
        dev = f'{os.major(out.stat().st_dev)}:{os.minor(out.stat().st_dev)}'.encode()
        unknown = Path('/unexposed/site/src/out')
        with self.assertRaisesRegex(ValueError, 'mounted from outside'):
            cipd.require_sync_solutions(self.site, ['src/out'], mounts=[(dev, unknown, out)])
        # A view exposing the actual parent establishes that the subtree is
        # mounted back under the original site and name.
        owned = [(dev, self.site, self.site), (dev, out, out)]
        cipd.require_sync_solutions(self.site, ['src/out'], mounts=owned)
        cipd.require_sync_solutions(self.site, ['src/out'], mounts=[(dev, Path('/'), out)])

    def test_guard_checks_each_recursive_deps_before_conversion(self):
        from types import SimpleNamespace
        from gclient_sync import guard_dependencies

        events = []
        class Dependency:
            root = SimpleNamespace(root_dir=str(self.site))

            def _deps_to_objects(self, deps, relative):
                events.append(('convert', list(deps)))
                return ['converted']

        def inspect(site, names, *, files):
            self.assertEqual(files, [])
            self.assertEqual(site, self.site)
            events.append(('check', names))
            if 'src/nested/pending' in names:
                raise ValueError('fixture requires approval')

        guard_dependencies(SimpleNamespace(Dependency=Dependency), inspect)
        dep = Dependency()
        with patch.object(Path, 'cwd', return_value=self.site):
            self.assertEqual(dep._deps_to_objects({'src/nested': {}, 'src/disabled': None}, False), ['converted'])
            with self.assertRaisesRegex(ValueError, 'requires approval'):
                dep._deps_to_objects({'src/nested/pending': {'dep_type': 'gcs'}}, True)
        self.assertEqual(events, [('check', ['src/nested']), ('convert', ['src/nested', 'src/disabled']),
                                  ('check', ['src/nested/pending'])])

    def test_gcs_output_admission_precedes_dependency_conversion(self):
        from types import SimpleNamespace
        from gclient_sync import guard_dependencies

        converted = []
        class Dependency:
            root = SimpleNamespace(root_dir=str(self.site))
            def _deps_to_objects(self, deps, relative):
                converted.append(deps)

        def marker(name):
            return '.' + name.replace('/', '_').replace('.', '_') + '_is_first_class_gcs'

        client = SimpleNamespace(Dependency=Dependency,
                                 download_from_google_storage=SimpleNamespace(construct_migration_file_name=marker))
        guard_dependencies(client, cipd.require_sync_solutions)
        directory = self.source / 'assets'
        directory.mkdir()
        (directory / 'data').mkdir()
        (directory / 'data' / 'asset.bin').touch()
        obj = {'object_name': 'fixtures/asset.bin', 'output_file': 'data/asset.bin'}
        graph = {'src/assets': {'dep_type': 'gcs', 'objects': [obj]}}
        with patch.object(Path, 'cwd', return_value=self.site):
            Dependency()._deps_to_objects(graph, False)
            self.assertEqual(converted, [graph])
            for filename in ('data', str(self.job / 'asset.bin'), '../asset.bin'):
                with self.subTest(filename=filename), self.assertRaises(ValueError):
                    Dependency()._deps_to_objects({'src/assets': {'dep_type': 'gcs', 'objects': [
                        {**obj, 'output_file': filename}]}}, False)
            self.assertEqual(len(converted), 1)
            if os.name == 'posix':
                alias = directory / 'other'
                alias.symlink_to(self.job, target_is_directory=True)
                with self.assertRaisesRegex(ValueError, 'physical directory'):
                    Dependency()._deps_to_objects({'src/assets': {'dep_type': 'gcs', 'objects': [
                        {**obj, 'output_file': 'other/object'}]}}, False)
                alias.unlink()
                for leaf in ('.fixtures_asset.bin', '.fixtures_asset_bin_hash', marker(obj['object_name'])):
                    entry = directory / leaf
                    entry.symlink_to(self.job / 'unused')
                    with self.subTest(leaf=leaf), self.assertRaisesRegex(ValueError, 'unshared gclient output'):
                        Dependency()._deps_to_objects({'src/assets': {'dep_type': 'gcs', 'objects': [
                            {'object_name': obj['object_name']}]}}, False)
                    entry.unlink()
                self.assertEqual(len(converted), 1)
        self.assertFalse((self.job / 'asset.bin').exists())
        self.assertFalse((self.job / 'unused').exists())

    def test_sibling_deps_target_is_checked_on_the_selected_host(self):
        from types import SimpleNamespace
        from gclient_sync import guard_dependencies

        events = []
        class Dependency:
            root = SimpleNamespace(root_dir=str(self.site))
            def __init__(self, targets, variables):
                self.target_os, self.variables = targets, variables
            def get_vars(self):
                return self.variables
            def _deps_to_objects(self, deps, relative):
                events.append('converted')

        guard_dependencies(SimpleNamespace(Dependency=Dependency), cipd.require_sync_solutions, android_host=False)
        with patch.object(Path, 'cwd', return_value=self.site):
            Dependency(['mac'], {'checkout_android': False})._deps_to_objects({}, False)
            for targets, variables in ((['mac', 'android'], {}), (['mac'], {'checkout_android': 'True'})):
                with self.subTest(targets=targets), self.assertRaisesRegex(ValueError, 'requires Linux x64'):
                    Dependency(targets, variables)._deps_to_objects({}, False)
        self.assertEqual(events, ['converted'])

    def test_gn_args_output_is_checked_before_dependency_conversion(self):
        from types import SimpleNamespace
        from gclient_sync import guard_dependencies

        converted = []
        class Dependency:
            root = SimpleNamespace(root_dir=str(self.site))
            def __init__(self, name, gn_args_file):
                self.name, self._gn_args_file = name, gn_args_file
            def _deps_to_objects(self, deps, relative):
                converted.append(self.name)

        guard_dependencies(SimpleNamespace(Dependency=Dependency), cipd.require_sync_solutions)
        config = self.source / 'build' / 'config'
        config.mkdir(parents=True, exist_ok=True)
        output = config / 'gclient_args.gni'
        output.write_text('# Generated from DEPS\n')
        # The pinned DEPS uses a root-relative path. use_relative_paths
        # resolves the same file from the dependency directory.
        forms = (('src/build/config/gclient_args.gni', False), ('build/config/gclient_args.gni', True))
        with patch.object(Path, 'cwd', return_value=self.site):
            Dependency('src', 'args.gni')._deps_to_objects({}, False)
            for filename, relative in forms:
                Dependency('src', filename)._deps_to_objects({}, relative)
            shared = self.job / 'other-site-gclient_args.gni'
            os.link(output, shared)
            for filename, relative in forms:
                with self.subTest(relative=relative), self.assertRaisesRegex(ValueError, 'unshared gclient output'):
                    Dependency('src', filename)._deps_to_objects({}, relative)
            shared.unlink()
            if os.name == 'posix':
                output.unlink()
                output.symlink_to(self.job / 'unused')
                with self.assertRaisesRegex(ValueError, 'unshared gclient output'):
                    Dependency('src', forms[0][0])._deps_to_objects({}, False)
        self.assertEqual(converted, ['src', 'src', 'src'])
        self.assertFalse((self.job / 'unused').exists())

    def test_rotation_preserves_registered_git_and_package_state(self):
        (self.source / '.git/info/exclude').write_text('/' + str(self.payload.relative_to(self.source).as_posix()) + '\n')
        next_src = self.site / 'src.next'
        shutil.copytree(self.source, next_src, symlinks=True)
        self.site.joinpath('.gclient_entries').write_text(
            'entries = ' + repr({'src': 'fixture', self.subdir + ':fixture': 'fixture@version'}))
        before = self.source.stat(), next_src.stat()
        cipd.require_rotation_registrations(self.site)
        unexpected = next_src / 'local-input.gni'
        unexpected.touch()
        with self.assertRaisesRegex(ValueError, 'untracked files'):
            cipd.require_rotation_registrations(self.site)
        unexpected.unlink()
        incoming = next_src / self.payload.relative_to(self.source)
        self.replace_bytes(incoming, b'other jar')
        with self.assertRaisesRegex(ValueError, 'dependency file differs'):
            cipd.require_rotation_registrations(self.site)
        self.assertTrue(os.path.samestat(before[0], self.source.stat()))
        self.assertTrue(os.path.samestat(before[1], next_src.stat()))

    def test_sync_admits_only_private_metadata_and_contained_gcs_members(self):
        for name in ('.gclient_entries', '.gcs_entries', '.gclient_previous_sync_commits',
                     '.gclient_previous_custom_vars'):
            shared = self.site / name
            os.link(self.deps, shared)
            with self.assertRaisesRegex(ValueError, 'unshared gclient output'):
                cipd.require_previous_sync_paths(self.site, '.gclient')
            shared.unlink()
        (self.site / '.gcs_entries').write_text('{"src":{"src/assets":["fixture"]}}')
        assets = self.source / 'assets'
        assets.mkdir()
        manifest = assets / '.fixture_content_names'
        manifest.write_text('["./sub/data", "sub/"]')
        cipd.require_previous_sync_paths(self.site, '.gclient')
        manifest.write_text('["../other/file"]')
        with self.assertRaisesRegex(ValueError, 'cleanup path'):
            cipd.require_previous_sync_paths(self.site, '.gclient')

    def test_incoming_archive_is_checked_before_extraction(self):
        from types import SimpleNamespace
        from gclient_sync import guard_extraction

        class Archive:
            root = SimpleNamespace(root_dir=str(self.site))
            output_dir = self.source
            artifact_output_file = self.job / 'asset.zip'
            def _MaybeExtractArtifact(self):
                with zipfile.ZipFile(self.artifact_output_file) as archive:
                    archive.extractall(self.output_dir)

        guard_extraction(SimpleNamespace(GcsDependency=Archive), cipd.require_sync_solutions)
        with zipfile.ZipFile(Archive.artifact_output_file, 'w') as archive:
            archive.writestr('new-file', b'updated')
        dest = self.source / 'new-file'
        os.link(self.deps, dest)
        with self.assertRaisesRegex(ValueError, 'unshared gclient output'):
            Archive()._MaybeExtractArtifact()
        dest.unlink()
        Archive()._MaybeExtractArtifact()
        self.assertEqual(dest.read_bytes(), b'updated')

    def test_archive_links_can_be_extracted_again_without_external_aliases(self):
        import io
        import tarfile
        from types import SimpleNamespace
        from gclient_sync import guard_extraction

        class Archive:
            root = SimpleNamespace(root_dir=str(self.site))
            output_dir = self.source
            artifact_output_file = self.job / 'links.tar'
            def _MaybeExtractArtifact(self):
                with tarfile.open(self.artifact_output_file) as archive:
                    archive.extractall(self.output_dir)

        guard_extraction(SimpleNamespace(GcsDependency=Archive), cipd.require_sync_solutions)
        with tarfile.open(Archive.artifact_output_file, 'w') as archive:
            data = tarfile.TarInfo('archive-data')
            data.size = 4
            archive.addfile(data, io.BytesIO(b'data'))
            for name, kind in (('archive-alias', tarfile.SYMTYPE), ('archive-hard', tarfile.LNKTYPE)):
                link = tarfile.TarInfo(name)
                link.type, link.linkname = kind, 'archive-data'
                archive.addfile(link)
        Archive()._MaybeExtractArtifact()
        Archive()._MaybeExtractArtifact()
        self.assertEqual((self.source / 'archive-alias').read_bytes(), b'data')
        os.link(self.source / 'archive-data', self.job / 'outside-alias')
        with self.assertRaisesRegex(ValueError, 'external alias'):
            Archive()._MaybeExtractArtifact()

    def test_existing_dependency_requires_its_own_worktree(self):
        from types import SimpleNamespace
        from gclient_sync import guard_dependencies

        class Dependency:
            root = SimpleNamespace(root_dir=str(self.site))
            def _deps_to_objects(self, deps, relative):
                return list(deps)

        guard_dependencies(SimpleNamespace(Dependency=Dependency), cipd.require_sync_solutions)
        with patch.object(Path, 'cwd', return_value=self.site):
            self.assertEqual(Dependency()._deps_to_objects({'src': {}}, False), ['src'])
            alias = self.site / 'alias'
            alias.mkdir()
            (alias / '.git').write_text('gitdir: ../src/.git\n')
            with self.assertRaisesRegex(ValueError, 'Git metadata'):
                Dependency()._deps_to_objects({'alias': {}}, False)
            os.link(self.source / '.git/config', alias / 'config')
            with self.assertRaisesRegex(ValueError, 'Shared Git metadata'):
                Dependency()._deps_to_objects({'src': {}}, False)
            (alias / 'config').unlink()
            self.git('config', 'core.worktree', str(self.job))
            with self.assertRaisesRegex(ValueError, 'worktree root'):
                Dependency()._deps_to_objects({'src': {}}, False)

    def test_rotation_preserves_consumed_android_build_number(self):
        counter = Path('out/AegisAndroid/.aegis-ci/build-number.json')
        for name in ('src', 'src.next'):
            (self.site / name / counter).parent.mkdir(parents=True)
        (self.source / counter).write_text('{"number": 9}')
        incoming = self.site / 'src.next' / counter
        for value in (None, 8, 9, 10):
            if value is not None:
                incoming.write_text(json.dumps({'number': value}))
            if value is None or value < 9:
                with self.assertRaisesRegex(ValueError, 'lower the consumed'):
                    cipd.require_rotation_counter(self.site)
            else:
                cipd.require_rotation_counter(self.site)

    @unittest.skipUnless(os.name == 'posix', 'POSIX permissions')
    def test_rotation_rejects_executable_git_configuration(self):
        prepared = shutil.copytree(self.source, self.site / 'src.next', symlinks=True)
        for name, value in (('core.fsmonitor', '/tmp/execute'), ('core.hooksPath', '/tmp/hooks'),
                            ('filter.custom.clean', 'execute'), ('diff.custom.textconv', 'execute')):
            with self.subTest(name=name):
                subprocess.run(['git', '-C', str(prepared), 'config', name, value], check=True)
                with self.assertRaisesRegex(ValueError, 'Executable Git configuration'):
                    cipd.require_rotation_registrations(self.site)
                subprocess.run(['git', '-C', str(prepared), 'config', '--unset', name], check=True)
        hook = prepared / '.git/hooks/pre-commit'
        hook.write_text('#!/bin/sh\nexit 0\n')
        hook.chmod(0o755)
        with self.assertRaisesRegex(ValueError, 'Executable Git hooks'):
            cipd.require_rotation_registrations(self.site)

    @unittest.skipUnless(os.name == 'posix', 'POSIX permissions')
    def test_rotation_checks_git_reader_access(self):
        prepared = shutil.copytree(self.source, self.site / 'src.next', symlinks=True)
        metadata = prepared / '.git'
        mode = stat.S_IMODE(metadata.stat().st_mode)
        metadata.chmod(mode & ~0o222)
        try:
            with self.assertRaisesRegex(ValueError, 'permissions differ'):
                cipd.require_rotation_registrations(self.site)
        finally:
            metadata.chmod(mode)
        for name in ('.git', '.git/HEAD', '.git/objects', 'DEPS'):
            target = prepared / name
            original = stat.S_IMODE(target.stat().st_mode)
            target.chmod(original ^ stat.S_IRGRP)
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, 'permissions differ'):
                cipd.require_rotation_registrations(self.site)
            target.chmod(original)

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Linux writer lease')
    def test_writer_rejects_external_git_metadata(self):
        external = self.job / 'external'
        shutil.move(self.source / '.git', external)
        (self.source / '.git').write_text(f'gitdir: {external}\n')
        with self.assertRaisesRegex(ValueError, 'Git metadata'):
            cipd.require_writable_site(self.site)

    def test_rotation_checks_incomplete_registrations(self):
        prepared = shutil.copytree(self.source, self.site / 'src.next', symlinks=True)
        disabled = 'src/buildtools/win-format'
        (self.site / '.gcs_entries').write_text(json.dumps({'src': {self.subdir: ['fixture'], disabled: ['win']}}))
        cipd.require_rotation_registrations(self.site)
        (self.site / disabled).mkdir(parents=True)
        with self.assertRaises(FileNotFoundError):
            cipd.require_rotation_registrations(self.site)
        (self.site / disabled).rmdir()
        (prepared / 'DEPS').write_bytes(self.deps.read_bytes() + b'# different declarations\n')
        subprocess.run(['git', '-C', str(prepared), '-c', 'user.email=test@example.invalid',
                        '-c', 'user.name=Test', '-c', 'commit.gpgSign=false', 'commit', '-qam', 'changed'], check=True)
        with self.assertRaisesRegex(ValueError, 'dependency file differs'):
            cipd.require_rotation_registrations(self.site)
        subprocess.run(['git', '-C', str(prepared), 'checkout', '-q', '--detach', 'HEAD~1'], check=True)
        self.replace_bytes(prepared / self.payload.relative_to(self.source), b'changed')
        with self.assertRaisesRegex(ValueError, 'dependency file differs'):
            cipd.require_rotation_registrations(self.site)
        (self.site / '.gcs_entries').unlink()
        extra = prepared / 'third_party/extra'
        subprocess.run(['git', 'clone', '-q', '--no-local', str(self.source), str(extra)], check=True)
        (extra / 'DEPS').write_bytes(b'dirty')
        with self.assertRaisesRegex(ValueError, 'lacks the registered Git dependency'):
            cipd.require_rotation_registrations(self.site)
        extra.rename(self.job / 'extra')
        nested = self.source / 'v8'
        subprocess.run(['git', 'clone', '-q', str(self.source), str(nested)], check=True)
        with self.assertRaisesRegex(ValueError, 'lacks the registered Git dependency'):
            cipd.require_rotation_registrations(self.site)
        linked = self.job / 'linked'
        subprocess.run(['git', '-C', str(nested), 'worktree', 'add', '-q', '--detach', str(linked)], check=True)
        with self.assertRaisesRegex(ValueError, 'Registered linked Git worktrees'):
            cipd.require_rotation_registrations(self.site)

    def test_rotation_preserves_generated_settings_and_patch_history(self):
        self.deps.write_text('deps = {}')
        self.git('add', 'DEPS')
        self.commit()
        prepared = self.site / 'src.next'
        subprocess.run(['git', 'clone', '-q', '--no-local', '--depth=1', str(self.source), str(prepared)], check=True)
        with self.assertRaisesRegex(ValueError, 'offline replay'):
            cipd.require_rotation_registrations(self.site)
        (self.site / '.gclient_entries').write_text("entries = {'src':'fixture'}")
        with self.assertRaisesRegex(ValueError, 'offline replay'):
            cipd.require_rotation_registrations(self.site)
        for directory in (self.source, prepared):
            generated = directory / 'build/config/gclient_args.gni'
            generated.parent.mkdir(parents=True)
            generated.write_text('checkout_android = ' + str(directory == self.source).lower())
        with self.assertRaisesRegex(ValueError, 'dependency file differs'):
            cipd.require_rotation_registrations(self.site)

    def prepare_generated_rotation(self, names):
        ignored = []
        for name in sorted(names):
            relative = name.removeprefix('src/')
            generated = self.source / relative
            generated.parent.mkdir(parents=True, exist_ok=True)
            generated.write_bytes(b'fixture generated input\n')
            ignored.append('/' + relative)
        with (self.source / '.git/info/exclude').open('a', encoding='ascii') as exclude:
            exclude.write('\n'.join(ignored) + '\n')
        prepared = self.site / 'src.next'
        shutil.copytree(self.source, prepared)
        return prepared

    def test_rotation_requires_all_materialized_generated_files(self):
        prepared = self.prepare_generated_rotation(snapshots.REQUIRED_GENERATED_FILES)
        (self.site / '.gclient_entries').write_text("entries = {'src':'fixture'}")
        for name in sorted(snapshots.REQUIRED_GENERATED_FILES):
            incoming = prepared / name.removeprefix('src/')
            original = incoming.read_bytes()
            with self.subTest(name=name, change='omitted'):
                incoming.unlink()
                try:
                    with self.assertRaises(FileNotFoundError) as error:
                        cipd.require_rotation_registrations(self.site)
                    self.assertEqual(Path(error.exception.filename), incoming)
                finally:
                    incoming.write_bytes(original)
            with self.subTest(name=name, change='bytes'):
                incoming.write_bytes(original.upper())
                try:
                    with self.assertRaisesRegex(ValueError, 'dependency file differs'):
                        cipd.require_rotation_registrations(self.site)
                finally:
                    incoming.write_bytes(original)
        cipd.require_rotation_registrations(self.site)

    def test_rotation_accepts_legacy_generated_file_subset(self):
        name = snapshots.GCLIENT_ARGS
        prepared = self.prepare_generated_rotation([name])
        cipd.require_rotation_registrations(self.site)
        (self.site / name).unlink()
        incoming = prepared / name.removeprefix('src/')
        with self.assertRaises(FileNotFoundError) as error:
            cipd.require_rotation_registrations(self.site)
        self.assertEqual(Path(error.exception.filename), self.site / name)
        incoming.unlink()
        cipd.require_rotation_registrations(self.site)

    def test_rotation_rejects_shared_generated_file_on_either_side(self):
        name = 'src/build/util/LASTCHANGE'
        prepared = self.prepare_generated_rotation([name])
        shared = self.site / 'shared-generated'
        for target in (self.site / name, prepared / name.removeprefix('src/')):
            with self.subTest(target=target):
                os.link(target, shared)
                try:
                    with self.assertRaisesRegex(ValueError, 'unshared gclient output'):
                        cipd.require_rotation_registrations(self.site)
                finally:
                    shared.unlink()

    @unittest.skipUnless(os.name == 'posix', 'POSIX symlinks and file permissions')
    def test_rotation_checks_generated_file_containment_and_permissions(self):
        name = 'src/build/util/LASTCHANGE'
        prepared = self.prepare_generated_rotation([name])
        incoming = prepared / name.removeprefix('src/')
        (self.site / name).chmod(0o644)
        incoming.chmod(0o600)
        with self.assertRaisesRegex(ValueError, 'permissions differ'):
            cipd.require_rotation_registrations(self.site)
        incoming.chmod(0o644)
        redirected = incoming.parent.rename(self.site / 'redirected-generated')
        incoming.parent.symlink_to(redirected, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, 'physical directory'):
            cipd.require_rotation_registrations(self.site)

    def test_rotation_accepts_committed_crlf_and_checks_tracked_access(self):
        (self.source / '.gitattributes').write_bytes(b'* text eol=lf\n*.bat text eol=crlf\n')
        script = self.source / 'fixture.bat'
        script.write_bytes(b'echo fixture\r\n')
        self.git('add', '.gitattributes', 'fixture.bat')
        self.commit()
        prepared = self.site / 'src.next'
        subprocess.run(['git', 'clone', '-q', str(self.source), str(prepared)], check=True)
        (self.site / '.gclient_entries').write_text("entries = {'src':'fixture'}")
        self.assertEqual((prepared / script.name).read_bytes(), script.read_bytes())
        cipd.require_rotation_registrations(self.site)
        if os.name == 'posix':
            script.chmod(0o644)
            (prepared / script.name).chmod(0o600)
            with self.assertRaisesRegex(ValueError, 'permissions differ'):
                cipd.require_rotation_registrations(self.site)

    def test_rotation_rejects_crlf_authorized_only_by_info_attributes(self):
        (self.source / '.gitattributes').write_bytes(b'.gitattributes text eol=lf\nfixture.bat text eol=lf\n')
        script = self.source / 'fixture.bat'
        script.write_bytes(b'echo fixture\n')
        self.git('add', '.gitattributes', script.name)
        self.commit()
        prepared = self.site / 'src.next'
        subprocess.run(['git', 'clone', '-q', str(self.source), str(prepared)], check=True)
        (prepared / '.git/info/attributes').write_bytes(b'fixture.bat text eol=crlf\n')
        (prepared / script.name).write_bytes(b'echo fixture\r\n')
        with self.assertRaisesRegex(ValueError, r'differs from the registered commit: .*fixture\.bat'):
            cipd.require_rotation_registrations(self.site)

    def test_rotation_checks_independent_cipd_install_without_gclient_entries(self):
        next_src = self.site / 'src.next'
        shutil.copytree(self.source, next_src, symlinks=True)
        (self.site / '.cipd').mkdir()

        original_run = cipd.run_tool

        def inventory(args, **options):
            if args[0] != 'fixture-cipd':
                return original_run(args, **options)
            self.assertEqual(args[1:5], ['installed', '-root', str(self.site), '-json-output'])
            Path(args[5]).write_text(json.dumps({'result': self.registrations}))

        with (patch.dict(os.environ, {'CUSTOM_CIPD_CLIENT': 'fixture-cipd'}),
              patch.object(cipd, 'run_tool', side_effect=inventory)):
            cipd.require_rotation_registrations(self.site)
            self.replace_bytes(next_src / self.payload.relative_to(self.source), b'other jar')
            with self.assertRaisesRegex(ValueError, 'dependency file differs'):
                cipd.require_rotation_registrations(self.site)

    @unittest.skipUnless(os.name == 'posix', 'POSIX installed package permissions')
    def test_rotation_preserves_package_access_modes(self):
        prepared = shutil.copytree(self.source, self.site / 'src.next', symlinks=True)
        (self.site / '.gclient_entries').write_text('entries = ' + repr({self.subdir + ':fixture': 'install'}))
        incoming = prepared / self.payload.relative_to(self.source)
        for entry, mode in ((incoming, 0o644), (incoming, 0o400), (incoming.parent, 0o700)):
            original = stat.S_IMODE(entry.stat().st_mode)
            if original == mode:
                mode ^= 0o010
            with self.subTest(entry=entry.name, mode=oct(mode)):
                entry.chmod(mode)
                try:
                    with self.assertRaisesRegex(ValueError, 'dependency permissions differ'):
                        cipd.require_rotation_registrations(self.site)
                finally:
                    entry.chmod(original)
        cipd.require_rotation_registrations(self.site)

    def test_rotation_preserves_registrations_under_prepared_name(self):
        prepared = shutil.copytree(self.source, self.site / 'src.next', symlinks=True)
        reverse_package = 'src.next/' + self.subdir.split('/', 1)[1]
        entries = self.site / '.gclient_entries'
        entries.write_text('entries = ' + repr({reverse_package + ':fixture': 'installed'}))
        cipd.require_rotation_registrations(self.site)
        self.replace_bytes(self.payload, b'different jar')
        with self.assertRaisesRegex(ValueError, 'dependency file differs'):
            cipd.require_rotation_registrations(self.site)
        entries.unlink()
        (self.site / '.cipd').mkdir()
        original = cipd.run_tool

        def installed(args, **kwargs):
            if args[0] != 'fixture-cipd':
                return original(args, **kwargs)
            Path(args[-1]).write_text(json.dumps({'result': {reverse_package: ['installed']}}))

        with (patch.dict(os.environ, {'CUSTOM_CIPD_CLIENT': 'fixture-cipd'}),
              patch.object(cipd, 'run_tool', side_effect=installed)):
            with self.assertRaisesRegex(ValueError, 'dependency file differs'):
                cipd.require_rotation_registrations(self.site)
            self.replace_bytes(self.payload, (prepared / self.payload.relative_to(self.source)).read_bytes())
            cipd.require_rotation_registrations(self.site)
        (self.site / '.cipd').rmdir()
        entries.write_text("entries = {'src.next': 'prepared tree'}")
        self.deps.write_bytes(self.deps.read_bytes() + b'# local modification\n')
        with self.assertRaisesRegex(ValueError, 'Prepared Git file differs'):
            cipd.require_rotation_registrations(self.site)

    def test_rotation_requires_a_portable_configured_git_worktree(self):
        prepared = shutil.copytree(self.source, self.site / 'src.next', symlinks=True)
        for directory in (self.source, prepared):
            git = ['git', '-C', str(directory), 'config', 'core.worktree']
            for value in (str(directory), '../../' + directory.name):
                subprocess.run([*git, value], check=True)
                with self.subTest(value=value), self.assertRaisesRegex(ValueError, 'Configured Git worktree'):
                    cipd.require_rotation_registrations(self.site)
            subprocess.run([*git, '..'], check=True)
            cipd.require_rotation_registrations(self.site)

    @unittest.skipUnless(os.name == 'posix', 'POSIX ownership and directory traversal')
    def test_rotation_preserves_package_owner_group_and_traversal(self):
        prepared = shutil.copytree(self.source, self.site / 'src.next', symlinks=True)
        (self.site / '.gclient_entries').write_text('entries = ' + repr({self.subdir + ':fixture': 'pinned'}))
        incoming = prepared / self.payload.relative_to(self.source)
        metadata = incoming.lstat()
        for index in (stat.ST_UID, stat.ST_GID):
            changed = list(metadata)
            changed[index] += 1
            with self.subTest(index=index), self.assertRaisesRegex(ValueError, 'dependency permissions differ'):
                cipd.require_matching_access(self.payload, incoming, self.payload.lstat(), os.stat_result(changed))
        parent = prepared / 'third_party'
        previous = stat.S_IMODE(parent.stat().st_mode)
        parent.chmod(previous ^ stat.S_IXGRP)
        with self.assertRaisesRegex(ValueError, 'dependency permissions differ'):
            cipd.require_rotation_registrations(self.site)
        parent.chmod(previous)
        cipd.require_rotation_registrations(self.site)

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Linux POSIX ACLs')
    def test_rotation_checks_named_access_and_inherited_default_acls(self):
        import errno
        import struct

        prepared = shutil.copytree(self.source, self.site / 'src.next', symlinks=True)
        (self.site / '.gclient_entries').write_text('entries = ' + repr({self.subdir + ':fixture': 'install'}))
        for active, attr in ((self.payload, 'system.posix_acl_access'),
                             (self.source / 'third_party', 'system.posix_acl_default')):
            incoming = prepared / active.relative_to(self.source)
            perm = 5 if active.is_dir() else 4
            def acl(uid):
                entries = ((1, perm, -1), (2, perm, uid), (4, 0, -1), (16, perm, -1), (32, 0, -1))
                return struct.pack('<I', 2) + b''.join(struct.pack('<HHi', *entry) for entry in entries)
            try:
                os.setxattr(active, attr, acl(65534))
            except OSError as error:
                if error.errno == errno.ENOTSUP:
                    self.skipTest('temporary filesystem does not support POSIX ACLs')
                raise
            os.setxattr(incoming, attr, acl(65533))
            self.assertEqual(stat.S_IMODE(active.stat().st_mode), stat.S_IMODE(incoming.stat().st_mode))
            with self.subTest(attr=attr), self.assertRaisesRegex(ValueError, 'dependency ACL differs'):
                cipd.require_rotation_registrations(self.site)
            os.setxattr(incoming, attr, acl(65534))
            cipd.require_rotation_registrations(self.site)

    def test_rotation_checks_tracked_files_and_index_in_nested_dependency(self):
        dep = self.source / 'third_party' / 'engine'
        dep.mkdir(parents=True)
        (self.source / '.git/info/exclude').write_text('/third_party/\n')

        def git(directory, *args):
            return cipd.run_tool(['git', '-C', str(directory), *args])

        git(dep, 'init', '-q')
        (dep / 'build.gn').write_bytes(b'original\n')
        git(dep, 'add', 'build.gn')
        git(dep, '-c', 'user.email=test@example.invalid', '-c', 'user.name=Test',
            '-c', 'commit.gpgSign=false', 'commit', '-qm', 'dependency')
        next_src = shutil.copytree(self.source, self.site / 'src.next', symlinks=True)
        incoming = next_src / dep.relative_to(self.source)
        (self.site / '.gclient_entries').write_text(
            "entries = " + repr({'src': 'browser', 'src/third_party/engine': 'engine@' + 'f' * 40}))
        with self.assertRaisesRegex(ValueError, 'registered revision'):
            cipd.require_rotation_registrations(self.site)
        (self.site / '.gclient_entries').write_text("entries = {'src': 'browser', 'src/third_party/engine': 'engine'}")
        cipd.require_rotation_registrations(self.site)
        for flag in ('--skip-worktree', '--assume-unchanged'):
            with self.subTest(flag=flag):
                git(incoming, 'update-index', flag, 'build.gn')
                with self.assertRaisesRegex(ValueError, 'Git index hides tracked files'):
                    cipd.require_rotation_registrations(self.site)
                git(incoming, 'update-index', '--no' + flag[1:], 'build.gn')
        cipd.require_rotation_registrations(self.site)
        build_input = incoming / 'build.gn'
        build_input.write_bytes(b'modified\n')
        entries = self.site / '.gclient_entries'
        original_entries = entries.read_bytes()
        entries.write_text("entries = {'src.next/third_party/engine': 'engine'}")
        with self.assertRaisesRegex(ValueError, 'Prepared Git file differs'):
            cipd.require_rotation_registrations(self.site)
        entries.write_bytes(original_entries)
        with self.assertRaisesRegex(ValueError, 'Prepared Git file differs'):
            cipd.require_rotation_registrations(self.site)
        git(incoming, 'add', 'build.gn')
        build_input.write_bytes(b'original\n')
        with self.assertRaisesRegex(ValueError, 'Git index differs'):
            cipd.require_rotation_registrations(self.site)
        git(incoming, 'reset', '-q', 'HEAD', '--', 'build.gn')
        build_input.unlink()
        with self.assertRaises(FileNotFoundError):
            cipd.require_rotation_registrations(self.site)
        self.assertEqual((dep / 'build.gn').read_bytes(), b'original\n')

    @unittest.skipUnless(os.name == 'posix', 'Linux desktop checkout lease')
    def test_desktop_builds_hold_site_lock_in_gn_and_ninja(self):
        scripts = Path(cipd.__file__).resolve().parents[1]
        self.migration_fixture()
        marker = self.job / 'calls'
        for tool in ('gn', 'autoninja'):
            executable = self.job / tool
            executable.write_text(
                f'#!{sys.executable}\n'
                'import fcntl, os, sys\nfrom pathlib import Path\n'
                'lock = Path(os.environ["CHROMIUM_ROOT"]) / ".aegis-cipd.lock"\n'
                'with lock.open("rb") as stream:\n'
                '    try: fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)\n'
                '    except BlockingIOError: pass\n'
                '    else: sys.exit(93)\n'
                'with Path(os.environ["CALLS"]).open("a") as out: print(Path(sys.argv[0]).name, file=out)\n'
                'sys.exit(72 if Path(sys.argv[0]).name == "autoninja" else 0)\n')
            executable.chmod(0o755)
        node = self.job / 'node'
        node.write_text('#!/bin/sh\nexit 0\n')
        node.chmod(0o755)
        python3 = self.job / 'python3'
        python3.write_text(
            '#!/bin/sh\n'
            'if [ "$#" -eq 4 ] && [ "$1" = -B ] && [ "$2" = "$VERIFY_SOURCE" ] '
            '&& [ "$3" = --source ] && [ "$4" = "$VERIFY_SRC" ]; then exit 0; fi\n'
            'exec "$REAL_PYTHON" "$@"\n')
        python3.chmod(0o755)
        env = {**os.environ, 'PATH': str(self.job) + os.pathsep + os.environ['PATH'],
               'DEPOT_TOOLS_DIR': str(self.job), 'CHROMIUM_ROOT': str(self.site), 'CALLS': str(marker),
               'REAL_PYTHON': sys.executable, 'VERIFY_SOURCE': str(scripts / 'verify-build-source.py'),
               'VERIFY_SRC': str(self.source.resolve())}
        env.pop('OUT_DIR', None)
        for script in ('build.sh', 'build-release.sh'):
            command = ['bash', str(scripts / script)]
            with self.subTest(script=script), cipd.read_site(self.site):
                blocked = subprocess.run(command, env=env, capture_output=True, timeout=15)
                self.assertNotEqual(blocked.returncode, 0)
                self.assertIn(b'holds', blocked.stderr)
                self.assertFalse(marker.exists())
            completed = subprocess.run(command, env=env, capture_output=True, timeout=20)
            self.assertEqual(completed.returncode, 72, completed.stderr)
            self.assertEqual(marker.read_text().splitlines(), ['gn', 'autoninja'])
            marker.unlink()

    def symlink_or_skip(self, link, target, *, target_is_directory=False):
        try:
            link.symlink_to(target, target_is_directory=target_is_directory)
        except OSError as error:
            if os.name == 'nt' and getattr(error, 'winerror', None) == 1314:
                self.skipTest('Windows symlink creation requires permission (WinError 1314)')
            raise

    def test_rotation_accepts_external_git_cache_and_rejects_moving_alternate(self):
        prepared = self.site / 'src.next'
        subprocess.run(['git', 'clone', '-q', '--shared', str(self.source), str(prepared)], check=True)
        with self.assertRaisesRegex(ValueError, 'Git alternate would move'):
            cipd.require_rotation_registrations(self.site)
        prepared.rename(self.site / 'rejected')
        cache = self.job / 'reference cache'
        subprocess.run(['git', 'clone', '-q', '--bare', str(self.source), str(cache)], check=True)
        subprocess.run(['git', 'clone', '-q', '--shared', str(cache), str(prepared)], check=True)
        cipd.require_rotation_registrations(self.site)
        if os.name == 'posix':
            modes = {path: stat.S_IMODE(path.stat().st_mode)
                     for path in (self.site, self.source / '.git', prepared / '.git')}
            for path, mode in modes.items():
                path.chmod(mode | 0o111)
            try:
                with self.assertRaisesRegex(ValueError, 'permissions differ'):
                    cipd.require_rotation_registrations(self.site)
            finally:
                for path, mode in modes.items():
                    path.chmod(mode)
        with self.subTest(alternate='symlink inside the prepared checkout'):
            alias = prepared / 'cache-link'
            self.symlink_or_skip(alias, cache, target_is_directory=True)
            (prepared / '.git/objects/info/alternates').write_bytes((alias.as_posix() + '/objects\n').encode())
            with self.assertRaisesRegex(ValueError, 'Git alternate would move'):
                cipd.require_rotation_registrations(self.site)

    def test_rotation_checks_the_primary_object_directory_after_exchange(self):
        prepared = shutil.copytree(self.source, self.site / 'src.next', symlinks=True)
        # The first file and directory links check Windows symlink permission.
        index = prepared / '.git/index'
        index.rename(self.job / 'original-index')
        self.symlink_or_skip(index, self.source / '.git/index')
        with self.assertRaisesRegex(ValueError, 'Shared Git metadata'):
            cipd.require_rotation_registrations(self.site)
        index.unlink()
        (self.job / 'original-index').rename(index)
        refs = prepared / '.git' / 'refs'
        refs.rename(self.job / 'original-refs')
        self.symlink_or_skip(refs, self.source / '.git/refs', target_is_directory=True)
        with self.assertRaisesRegex(ValueError, 'would move'):
            cipd.require_rotation_registrations(self.site)
        refs.unlink()
        (self.job / 'original-refs').rename(refs)
        objects = prepared / '.git' / 'objects'
        objects.rename(self.job / 'original-objects')
        active = self.source / '.git' / 'objects'
        # Both links resolve now. After the exchange each points back at itself.
        for value in (active, Path('../../src/.git/objects')):
            with self.subTest(value=value):
                objects.symlink_to(value, target_is_directory=True)
                with self.assertRaisesRegex(ValueError, 'Git object directory would move'):
                    cipd.require_rotation_registrations(self.site)
                objects.unlink()
        cache = shutil.copytree(active, self.job / 'object cache', symlinks=True)
        objects.symlink_to(cache, target_is_directory=True)
        cipd.require_rotation_registrations(self.site)
        pack = cache / 'pack'
        packed_link = pack / 'linked.idx'
        packed_target = active / 'pack' / 'linked.idx'
        packed_target.touch()
        packed_link.symlink_to(packed_target)
        with self.assertRaisesRegex(ValueError, 'Git object directory would move'):
            cipd.require_rotation_registrations(self.site)
        packed_link.unlink()
        shutil.rmtree(pack)
        pack.symlink_to(active / 'pack', target_is_directory=True)
        with self.assertRaisesRegex(ValueError, 'Git object directory would move'):
            cipd.require_rotation_registrations(self.site)

    def test_rotation_checks_relative_gitfile_and_commondir_after_exchange(self):
        (self.source / '.git/info/exclude').write_text('/third_party/\n/component*\n')
        nested = self.source / 'component'
        subprocess.run(['git', 'clone', '-q', '--no-local', str(self.source), str(nested)], check=True)
        # Store the nested Git directory at a portable sibling path.
        (nested / '.git').rename(self.source / 'component.git')
        (nested / '.git').write_text('gitdir: ../component.git\n')
        common = self.source / 'component.common'
        common.mkdir()
        for name in ('objects', 'refs', 'config', 'packed-refs', 'hooks', 'info'):
            current = self.source / 'component.git' / name
            if current.exists():
                current.rename(common / name)
        (self.source / 'component.git' / 'commondir').write_text('../component.common\n')
        incoming = shutil.copytree(self.source, self.site / 'src.next', symlinks=True)
        (self.site / '.gclient_entries').write_text("entries = {'src/component': 'component'}")
        with self.assertRaisesRegex(ValueError, 'Git metadata'):
            cipd.require_rotation_registrations(self.site)
        for checkout in (self.source, incoming):
            for pointer, prefix, target in ((checkout / 'component/.git', 'gitdir: ', 'component.git'),
                                            (checkout / 'component.git/commondir', '', 'component.common')):
                previous = pointer.read_text()
                pointer.write_text(f'{prefix}../../{checkout.name}/{target}\n')
                with self.subTest(pointer=pointer), self.assertRaisesRegex(ValueError, 'Git directory reference'):
                    cipd.require_rotation_registrations(self.site)
                pointer.write_text(previous)
        for checkout in (self.source, incoming):
            storage = checkout / 'component.git'
            (storage / 'commondir').unlink()
            for entry in (checkout / 'component.common').iterdir():
                entry.rename(storage / entry.name)
            subprocess.run(['git', '-C', str(checkout / 'component'), 'config', 'core.worktree', '../component'],
                           check=True)
        cipd.require_rotation_registrations(self.site)

    def test_rotation_preserves_external_linked_worktrees(self):
        prepared = shutil.copytree(self.source, self.site / 'src.next', symlinks=True)
        linked = self.job / 'registered worktree'
        for repo in (self.source, prepared):
            with self.subTest(repo=repo.name):
                subprocess.run(['git', '-C', str(repo), 'worktree', 'add', '-q', '--detach', str(linked)],
                               check=True)
                with self.assertRaisesRegex(ValueError, 'Registered linked Git worktrees'):
                    cipd.require_rotation_registrations(self.site)
                self.assertEqual(cipd.run_tool(['git', '-C', str(linked), 'rev-parse', 'HEAD']).strip(),
                                 self.commit_id)
                subprocess.run(['git', '-C', str(repo), 'worktree', 'remove', str(linked)], check=True)
        cipd.require_rotation_registrations(self.site)

    @unittest.skipUnless(os.name == 'posix', 'POSIX shared directory lease')
    def test_reader_cannot_use_a_hidden_producer_lock(self):
        alias = self.job / 'producer'
        alias.symlink_to(self.site, target_is_directory=True)
        producer_lock = alias / '.aegis-cipd.lock'
        different = self.job / 'mounted-lock'
        different.touch()
        different_entry = different.stat()
        original_stat = Path.stat
        device = self.site.stat().st_dev
        dev = f'{os.major(device)}:{os.minor(device)}'.encode()
        mounts = [(dev, Path('/'), Path('/')), (dev, self.site, alias)]

        def stat_entry(path, *args, **kwargs):
            if path == producer_lock:
                return different_entry
            return original_stat(path, *args, **kwargs)

        with (patch.object(sys, 'platform', 'linux'), patch.object(cipd, 'linux_mounts', return_value=mounts),
              patch.object(Path, 'stat', stat_entry)):
            with cipd.read_site(self.site) as fd:
                mounts.append((b'99:1', Path('/'), producer_lock))
                for android in (True, False):
                    with self.assertRaisesRegex(ValueError, 'registered Android mount view'):
                        cipd.check_site_lock(self.site, fd, android=android)
            with self.assertRaisesRegex(ValueError, 'registered Android mount view'), cipd.read_site(self.site):
                self.fail('accepted the underlying lock')

    def test_previous_gclient_dependencies_stay_in_the_selected_site(self):
        entries = self.site / '.gclient-other_entries'
        safe = {'src': 'chromium', 'second/dependency': 'revision', 'src/tool:infra/tool': 'version'}
        entries.write_text('entries = ' + repr(safe))
        cipd.require_previous_sync_paths(self.site, '.gclient-other')
        for prior in ('../other/dependency', '../other:infra/tool'):
            entries.write_text('entries = ' + repr({**safe, prior: 'pinned'}))
            with self.subTest(prior=prior), self.assertRaisesRegex(ValueError, 'registered Chromium site'):
                cipd.require_previous_sync_paths(self.site, '.gclient-other')
        cipd.require_previous_sync_paths(self.site, '.gclient')

    def test_mounted_tool_source_requires_explicit_site(self):
        with patch.object(cipd, 'require_unmounted_source', side_effect=ValueError('mounted source')) as guard:
            with self.assertRaisesRegex(ValueError, 'mounted source'):
                self.verify()
            guard.assert_called_once_with(self.source)
            with self.assertRaisesRegex(ValueError, 'mounted source'):
                self.verify(site_root=self.site)
        # A real installation site with an ordinary src remains valid.
        self.assertEqual(self.verify(site_root=self.site)['receiptKind'], 'tool-inventory')

    def test_package_mounts_must_match_the_registered_view(self):
        original = self.source
        with tempfile.TemporaryDirectory() as temp:
            self.source = shutil.copytree(original, Path(temp).resolve() / 'mounted')
            # Model different package trees mounted under the same source root.
            with (patch.object(cipd, 'registered_source_identity', return_value=original.stat()),
                  self.assertRaisesRegex(ValueError, 'CIPD package view differs from the registered site')):
                self.verify(site_root=self.site)
        self.assertEqual(list(self.job.iterdir()), [])

    @unittest.skipUnless(os.name == 'posix', 'Linux mount view fixture')
    def test_hidden_tool_file_on_a_whole_site_bind_is_checked_before_copy_and_publication(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            alternate = root / 'producer'
            alternate.symlink_to(self.site, target_is_directory=True)
            tool = alternate / self.payload.relative_to(self.site)
            mounted = root / 'mounted-file'
            mounted.write_bytes(b'different producer tool')
            different = mounted.stat()
            original_stat = Path.stat
            original_verify = cipd.verify_installation
            device = self.site.stat().st_dev
            dev = f'{os.major(device)}:{os.minor(device)}'.encode()
            base_mounts = [(dev, Path('/'), Path('/')), (dev, self.site, alternate)]

            def stat_entry(path, *args, **kwargs):
                return different if path == tool else original_stat(path, *args, **kwargs)

            for stage in ('before copy', 'before publication'):
                hidden = stage == 'before copy'
                def mounts():
                    return [*base_mounts, (b'99:1', Path('/'), tool)] if hidden else base_mounts
                def finish(*args):
                    nonlocal hidden
                    result = original_verify(*args)
                    hidden = True
                    return result

                with (self.subTest(stage=stage), tempfile.TemporaryDirectory() as job,
                      patch.object(self, 'job', Path(job).resolve()), patch.object(sys, 'platform', 'linux'),
                      patch.object(Path, 'stat', stat_entry), patch.object(cipd, 'linux_mounts', side_effect=mounts),
                      patch.object(cipd, 'verify_archive', wraps=cipd.verify_archive) as copy,
                      patch.object(cipd, 'verify_installation', side_effect=finish)):
                    with self.assertRaisesRegex(ValueError, 'registered Android mount view'):
                        self.verify(site_root=self.site)
                    self.assertEqual(copy.called, stage == 'before publication')
                    self.assertEqual(list(self.job.iterdir()), [])

    def test_registered_source_cannot_be_replaced_before_publication(self):
        verify_installation = cipd.verify_installation

        def replace_source(*args):
            receipt = verify_installation(*args)
            previous = self.source.rename(self.site / 'original-src')
            shutil.copytree(previous, self.source)
            return receipt

        with (patch.object(cipd, 'verify_installation', side_effect=replace_source),
              self.assertRaisesRegex(ValueError, 'Registered CIPD source changed during verification')):
            self.verify(site_root=self.site)
        self.assertEqual(list(self.job.iterdir()), [])

    def test_tool_receipt_checks_head_and_deps_in_both_source_views(self):
        registered = self.source
        deps = self.deps.read_bytes()
        package_directory = cipd.package_directory
        verify_archive = cipd.verify_archive
        with tempfile.TemporaryDirectory() as temp:
            self.source = shutil.copytree(registered, Path(temp).resolve() / 'source-view')
            for change in ('head', 'deps'):
                for when in ('before', 'during'):
                    with self.subTest(change=change, when=when):
                        def change_registered():
                            if change == 'head':
                                subprocess.run(['git', '-C', registered, '-c', 'user.name=Fixture',
                                                '-c', 'user.email=test@example.invalid', 'commit', '--allow-empty',
                                                '--no-gpg-sign', '-qm', 'registered revision'], check=True)
                            else:
                                self.deps.write_bytes(deps + b'\n# registered view\n')

                        def copy_archive(*args):
                            if when == 'during':
                                change_registered()
                            return verify_archive(*args)

                        if when == 'before':
                            change_registered()
                        # Only the checkout root and package views are shared.
                        with (patch.object(cipd, 'registered_source_identity', return_value=registered.stat()),
                              patch.object(cipd, 'package_directory',
                                           side_effect=lambda src, subdir: package_directory(registered, subdir)),
                              patch.object(cipd, 'verify_archive', side_effect=copy_archive),
                              self.assertRaisesRegex(ValueError, 'Registered Chromium HEAD|Chromium DEPS differs')):
                            self.verify(site_root=self.site)
                        self.assertEqual(list(self.job.iterdir()), [])
                        self.deps.write_bytes(deps)
                        subprocess.run(['git', '-C', registered, 'checkout', '-q', '--detach', self.commit_id], check=True)

    @unittest.skipUnless(os.name == 'posix', 'POSIX site lock')
    def test_replaced_lock_refuses_publication_and_discards_staging(self):
        verify_installation = cipd.verify_installation

        def replace_lock(*args):
            receipt = verify_installation(*args)
            lock = self.site / '.aegis-cipd.lock'
            lock.rename(self.site / '.old-lock')
            lock.touch()
            return receipt

        with (patch.object(cipd, 'verify_installation', side_effect=replace_lock),
              self.assertRaisesRegex(ValueError, 'site lock changed')):
            self.verify()
        self.assertEqual(list(self.job.iterdir()), [])

    def test_source_binding_ignores_inherited_git_repository_selection(self):
        foreign = self.site / 'other-checkout'
        cipd.run_tool(['git', 'clone', '--quiet', '--local', str(self.source), str(foreign)])
        cipd.run_tool(['git', '-C', str(foreign), '-c', 'user.name=Other',
                       '-c', 'user.email=other@example.invalid', '-c', 'commit.gpgSign=false',
                       'commit', '--quiet', '--allow-empty', '-m', 'different HEAD, same DEPS'])
        with patch.dict(os.environ, {'GIT_DIR': str(foreign / '.git'), 'GIT_WORK_TREE': str(self.source),
                                     'GIT_NO_LAZY_FETCH': '0'}):
            self.assertEqual(self.verify()['sourceHead'], self.commit_id)

    @unittest.skipUnless(os.name == 'posix', 'POSIX deployment modes')
    def test_copy_mode_requires_read_only_payloads_for_all_users(self):
        for base in (0o444, 0o555):
            pin = self.make_archive('example/tool', self.payload, base)
            archive = self.site / (pin['instance_id'] + '.cipd')
            for mode in (base | 0o002, base | 0o020, base | 0o200, base & ~0o044):
                with self.subTest(mode=oct(mode)):
                    self.payload.chmod(mode)
                    with self.assertRaisesRegex(ValueError, 'mode differs'):
                        cipd.verify_archive(archive, self.directory, pin)

    def test_uncommitted_and_committed_deps_drift(self):
        self.deps.write_text('changed')
        with self.assertRaisesRegex(ValueError, 'DEPS differs'):
            self.verify()
        self.git('add', 'DEPS')
        self.commit()
        self.deps.write_text('deps = {}')
        with self.assertRaisesRegex(ValueError, 'DEPS differs'):
            self.verify()

    def test_chromium_base_must_be_in_the_patched_history(self):
        (self.source / 'patched.txt').touch()
        self.git('add', 'patched.txt')
        self.commit()
        self.verify(expected_head=self.git('rev-parse', 'HEAD'))
        self.git('checkout', '-q', '--orphan', 'unrelated')
        self.commit()
        self.assertEqual(self.git('rev-parse', 'HEAD:DEPS'), self.git('rev-parse', self.commit_id + ':DEPS'))
        with self.assertRaisesRegex(ValueError, 'does not descend'):
            self.verify()

    def test_head_or_deps_change_during_scan_invalidates_receipt(self):
        verify_archive = cipd.verify_archive

        def change_source(*args):
            files = verify_archive(*args)
            if change == 'HEAD':
                (self.source / 'patch').touch()
                self.git('add', 'patch')
                self.commit()
            else:
                self.deps.write_text('changed during scan')
            return files

        for change in ('HEAD', 'DEPS'):
            with self.subTest(change=change), patch.object(cipd, 'verify_archive', side_effect=change_source):
                with self.assertRaisesRegex(ValueError, change):
                    self.verify(expected_head=self.git('rev-parse', 'HEAD'))

    def test_offline_staging_rejects_invalid_reference_before_creating_the_copy(self):
        destination = self.job / 'reference.cipd'
        with self.assertRaisesRegex(ValueError, 'Invalid offline CIPD archive'):
            cipd.stage_offline_archive(self.site, destination, self.pin['instance_id'])
        self.assertFalse(destination.exists())
        self.archive.write_bytes(b'incorrect archive')
        with self.assertRaisesRegex(ValueError, 'Archive differs'):
            cipd.stage_offline_archive(self.archive, destination, self.pin['instance_id'])
        self.assertFalse(destination.exists())

    @unittest.skipUnless(os.name == 'posix', 'Unix staging allocation')
    def test_cipd_reserve_covers_archive_and_actual_extraction_writes(self):
        floor = 8192
        archive_copy = self.job / 'reference.cipd'
        with patch.object(cipd.shutil, 'disk_usage', return_value=SimpleNamespace(free=floor)):
            with self.assertRaisesRegex(ValueError, 'free-space reserve'):
                cipd.stage_offline_archive(self.archive, archive_copy, self.pin['instance_id'], reserve=floor)
        self.assertFalse(archive_copy.exists())

        cipd.stage_offline_archive(self.archive, archive_copy, self.pin['instance_id'])
        staged = self.job / 'verified'
        staged.mkdir()
        # The archive metadata and file preflight fit. A write probe catches
        # space consumed between the preflight and the actual extraction.
        usage = [SimpleNamespace(free=2**30), SimpleNamespace(free=floor)]
        with patch.object(cipd.shutil, 'disk_usage', side_effect=usage):
            with self.assertRaisesRegex(ValueError, 'free-space reserve'):
                cipd.verify_archive(archive_copy, self.directory, self.pin, staged, reserve=floor)
        self.assertEqual((staged / self.payload.name).stat().st_size, 0)

    @unittest.skipUnless(os.name == 'posix', 'Unix child file limit')
    def test_cipd_child_cannot_write_an_inventory_or_archive_past_the_allocated_budget(self):
        floor = 8192
        block = os.statvfs(self.job).f_frsize
        command = ('from pathlib import Path; import sys; '
                   'Path(sys.argv[1]).write_bytes(b"x" * int(sys.argv[2]))')
        with patch.object(cipd.shutil, 'disk_usage', return_value=SimpleNamespace(free=floor + block * 2)):
            for name in ('installed.json', 'reference.cipd'):
                path = self.job / name
                with self.subTest(name=name), self.assertRaises(subprocess.CalledProcessError):
                    cipd.run_staging_tool([sys.executable, '-c', command, str(path), str(block * 4)], path, floor)
                self.assertLessEqual(path.stat().st_size, block)

    def test_offline_reference_is_private_before_hash_and_zip_read(self):
        verify_archive = cipd.verify_archive

        def change_reference(archive, directory, pin, output):
            self.assertTrue(archive.is_relative_to(self.job))
            self.assertFalse(archive.is_relative_to(output))
            self.assertFalse(archive.samefile(self.archive))
            self.archive.write_bytes(b'replaced in place')
            return verify_archive(archive, directory, pin, output)

        with patch.object(cipd, 'verify_archive', side_effect=change_reference):
            self.assertEqual(self.verify()['packages'][0]['instance'], self.pin['instance_id'])

    def test_job_uses_verified_bytes_after_shared_installation_is_repaired(self):
        original = cipd.checked_source_head

        def finish(*args):
            if check.call_count == 2:
                self.replace_bytes(self.payload, b'other jar')
            return original(*args)

        with patch.object(cipd, 'checked_source_head', side_effect=finish) as check:
            receipt = self.verify()
        private = Path(receipt['toolRoot']) / self.subdir / self.payload.name
        self.assertFalse(private.samefile(self.payload))
        self.assertEqual(private.read_bytes(), b'fixed jar')
        self.assertEqual(self.payload.read_bytes(), b'other jar')

    def test_private_tool_executes_after_shared_executable_is_replaced(self):
        if os.name != 'posix':
            self.skipTest('POSIX executable fixture')
        self.replace_bytes(self.payload, b'#!/bin/sh\necho verified\n')
        self.pin = self.make_archive('example/tool', self.payload, 0o555)
        self.packages = [self.pin]
        self.registrations = {self.subdir: [{'pin': self.pin}]}
        self.write_pins()
        private = Path(self.verify()['toolRoot']) / self.subdir / self.payload.name
        self.replace_bytes(self.payload, b'#!/bin/sh\necho replaced\n')
        self.assertEqual(cipd.run_tool([str(private)]).strip(), 'verified')
        self.assertEqual(cipd.run_tool([str(self.payload)]).strip(), 'replaced')

    @unittest.skipIf(os.name == 'nt', 'POSIX symlinks')
    def test_private_snapshot_keeps_pinned_dangling_ndk_links_local(self):
        self.pin = self.make_archive('example/ndk', self.payload, 0o444, link='lib/optional')
        (self.directory / 'alias').symlink_to('lib/optional')
        self.packages = [self.pin]
        self.registrations = {self.subdir: [{'pin': self.pin}]}
        self.write_pins()
        directory = Path(self.verify()['toolRoot']) / self.subdir
        self.assertEqual(os.readlink(directory / 'alias'), 'lib/optional')
        self.assertEqual((directory / 'alias').resolve(), directory / 'lib/optional')
        (self.directory / 'lib/optional').mkdir(parents=True)
        with self.assertRaisesRegex(ValueError, 'Unexpected installed package inventory'):
            self.verify()

    @unittest.skipUnless(os.name == 'posix', 'POSIX executable fixture')
    def test_unusable_private_executable_cannot_publish_receipt(self):
        self.pin = self.make_archive('example/gn', self.payload, 0o555)
        self.packages = [self.pin]
        self.registrations = {self.subdir: [{'pin': self.pin}]}
        self.write_pins()
        access = os.access

        def executable(path, mode):
            return False if Path(path).is_relative_to(self.job) and mode == os.X_OK else access(path, mode)

        with patch.object(os, 'access', side_effect=executable), self.assertRaisesRegex(ValueError, 'snapshot filesystem'):
            self.verify()
        self.assertEqual(list(self.job.iterdir()), [])

    def test_snapshot_opens_each_compressed_payload_only_once(self):
        opened = []
        original = zipfile.ZipFile.open

        def record(archive, name, *args, **kwargs):
            opened.append(name.filename if isinstance(name, zipfile.ZipInfo) else name)
            return original(archive, name, *args, **kwargs)

        with patch.object(zipfile.ZipFile, 'open', record):
            self.verify()
        self.assertEqual(opened.count(self.payload.name), 1)

    def test_failed_snapshot_leaves_no_partial_job_tools(self):
        self.replace_bytes(self.payload, b'other jar')
        with self.assertRaisesRegex(ValueError, 'bytes differ'):
            self.verify()
        self.assertEqual(list(self.job.iterdir()), [])

    @unittest.skipUnless(os.name == 'posix', 'POSIX copy-mode permissions')
    def test_generated_version_file_requires_exact_read_only_mode(self):
        version = '.versions/bundletool.cipd_version'
        self.pin = self.make_archive('example/bundletool', self.payload, 0o444, version_file=version)
        self.packages = [self.pin]
        self.registrations[self.subdir] = [{'pin': self.pin}]
        self.write_pins()
        metadata = self.directory / version
        for mode in (0o555, 0o1444, 0o4444):
            with self.subTest(mode=oct(mode)):
                metadata.chmod(mode)
                with self.assertRaisesRegex(ValueError, 'version file differs'):
                    self.verify()
        metadata.chmod(0o444)
        self.verify()

    def test_shared_package_directory_and_generated_version(self):
        tool = self.directory / 'another.jar'
        tool.write_bytes(b'another')
        version = '.versions/another.cipd_version'
        another = self.make_archive('example/another', tool, 0o444, version_file=version)
        self.packages.append(another)
        self.registrations[self.subdir].append({'pin': another})
        self.write_pins()
        expected = {'package_name': another['package'], 'instance_id': another['instance_id']}
        installed = json.dumps(expected, indent=2)
        self.replace_bytes(self.directory / version, installed.encode('utf-16'))
        with self.assertRaisesRegex(ValueError, 'version file differs'):
            self.verify()
        self.replace_bytes(self.directory / version, installed.encode('utf-8'))
        receipt = self.verify()
        self.assertEqual(len(receipt['packages']), 2)
        generated = (Path(receipt['toolRoot']) / self.subdir / version).read_bytes()
        self.assertNotEqual(generated, installed.encode('utf-8'))
        self.assertEqual(json.loads(generated.decode('utf-8')), expected)
        extra = self.directory / '.versions/extra.py'
        extra.touch()
        with self.assertRaisesRegex(ValueError, 'Unexpected'):
            self.verify()
        extra.unlink()
        for invalid in ('{}', ' ' * 65536):
            self.replace_bytes(self.directory / version, invalid.encode())
            with self.assertRaisesRegex(ValueError, 'version file differs'):
                self.verify()

    @unittest.skipIf(os.name == 'nt', 'POSIX CIPD deployment modes')
    def test_executable_available_to_runner_group_and_other_users(self):
        self.pin = self.make_archive('example/exec', self.payload, 0o500)
        archive = self.site / (self.pin['instance_id'] + '.cipd')
        self.payload.chmod(0o555)
        cipd.verify_archive(archive, self.directory, self.pin)
        # Some temporary directories assign a group the test user does not belong to.
        os.chown(self.payload, -1, os.getegid())
        for mode in (0o500, 0o1555, 0o4555, 0o2555):
            with self.subTest(mode=oct(mode)):
                self.payload.chmod(mode)
                self.assertEqual(stat.S_IMODE(self.payload.stat().st_mode), mode)
                with self.assertRaisesRegex(ValueError, 'mode differs'):
                    cipd.verify_archive(archive, self.directory, self.pin)

    def test_reference_archive_must_have_the_pinned_content_address(self):
        with self.archive.open('ab') as archive:
            archive.write(b'changed')
        with self.assertRaisesRegex(ValueError, 'Archive differs'):
            cipd.verify_archive(self.archive, self.directory, self.pin)

    @unittest.skipIf(os.name == 'nt', 'POSIX CIPD deployment modes')
    def test_copy_mode_rejects_regular_files_redirected_into_store(self):
        stored = self.site / '.cipd/pkgs/0/tool.jar'
        stored.parent.mkdir(parents=True)
        self.payload.rename(stored)
        self.payload.symlink_to(stored)
        with self.assertRaisesRegex(ValueError, 'file type'):
            cipd.verify_archive(self.archive, self.directory, self.pin)

    @unittest.skipIf(os.name == 'nt', 'POSIX CIPD deployment modes')
    def test_archived_symlink_is_bound_to_its_verified_target(self):
        link = self.directory / 'alias'
        for target in (self.payload.name, 'missing-internal-library.so', '../external'):
            with self.subTest(target=target):
                pin = self.make_archive('example/link', self.payload, 0o444, link=target)
                archive = self.site / (pin['instance_id'] + '.cipd')
                link.symlink_to(target)
                if target != '../external':
                    self.assertIn('alias', cipd.verify_archive(archive, self.directory, pin))
                    link.unlink()
                    link.symlink_to('changed-missing-library.so')
                    with self.assertRaisesRegex(ValueError, 'link differs'):
                        cipd.verify_archive(archive, self.directory, pin)
                else:
                    with self.assertRaisesRegex(ValueError, 'outside'):
                        cipd.verify_archive(archive, self.directory, pin)
                link.unlink()

    def test_missing_ninja_pin_cannot_issue_any_profile_receipt(self):
        pins = json.loads(cipd.PINS.read_text())
        del pins['packages']['src/third_party/ninja']
        for profile in ('apk', 'internal', 'aab'):
            with self.subTest(profile=profile), self.assertRaisesRegex(ValueError, 'Incomplete.*ninja'):
                cipd.required_packages(pins, profile)

    def test_missing_linker_or_dx_pin_prevents_affected_profile_receipts(self):
        for directory, blocked in (
            ('src/buildtools/third_party/mold/cipd', {'apk', 'internal', 'aab'}),
            ('src/third_party/aosp_dalvik/cipd', {'internal'}),
        ):
            pins = json.loads(cipd.PINS.read_text())
            del pins['packages'][directory]
            for profile in ('apk', 'internal', 'aab'):
                with self.subTest(directory=directory, profile=profile):
                    if profile in blocked:
                        with self.assertRaisesRegex(ValueError, 'Incomplete Android CIPD package pins'):
                            cipd.required_packages(pins, profile)
                    else:
                        self.assertNotIn(directory, cipd.required_packages(pins, profile))

    def test_file_changed_after_hashing_prevents_receipt(self):
        verify_archive = cipd.verify_archive

        def change_after_check(*args):
            files = verify_archive(*args)
            replacement = self.site / 'replacement'
            replacement.write_bytes(b'other jar')
            replacement.replace(self.payload)
            return files

        with patch.object(cipd, 'verify_archive', side_effect=change_after_check):
            with self.assertRaisesRegex(ValueError, 'changed during verification'):
                self.verify()

    @unittest.skipUnless(os.name == 'posix', 'POSIX site locking')
    def test_sync_and_verification_cannot_overlap(self):
        import fcntl
        fd = os.open(self.site / '.aegis-cipd.lock', os.O_CREAT | os.O_RDWR, 0o666)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with self.assertRaises(BlockingIOError):
            self.verify()

    @unittest.skipIf(os.name == 'nt', 'POSIX executable modes')
    def test_linux_executable_with_file_capabilities_is_rejected(self):
        pin = self.make_archive('example/exec', self.payload, 0o500)
        archive = self.site / (pin['instance_id'] + '.cipd')
        self.payload.chmod(0o555)
        with (patch.object(cipd.sys, 'platform', 'linux'),
              patch.object(cipd.os, 'listxattr', return_value=['security.capability'], create=True),
              self.assertRaisesRegex(ValueError, 'capabilities')):
            cipd.verify_archive(archive, self.directory, pin)

    @unittest.skipUnless(os.name == 'posix', 'POSIX site locking')
    def test_packaging_shares_a_readable_lock_and_preserves_inherited_exclusion(self):
        import fcntl

        common = Path(cipd.__file__).resolve().parents[1] / 'common.sh'
        lock = self.site / '.aegis-cipd.lock'
        self.source.chmod(0o755)
        env = {**os.environ, 'CHROMIUM_ROOT': str(self.site)}
        env.pop('AEGIS_CHROMIUM_SITE_LOCK_FD', None)
        args = ['bash', '-c', 'source "$1" && lock_chromium_cipd_site shared', 'fixture', str(common)]
        with lock.open('r+') as writer:
            lock.chmod(0o444)
            with lock.open('r') as inventory:
                fcntl.flock(inventory, fcntl.LOCK_SH)
                subprocess.run(args, env=env, check=True, capture_output=True, timeout=10)
                with lock.open('r') as reader:
                    fcntl.flock(reader, fcntl.LOCK_SH)
                    inherited = {**env, 'AEGIS_CHROMIUM_SITE_LOCK_FD': str(reader.fileno()),
                                 'AEGIS_CHROMIUM_SITE_LOCK_MODE': 'shared'}
                    subprocess.run(args, env=inherited, pass_fds=(reader.fileno(),),
                                   check=True, capture_output=True, timeout=10)
                    denied = subprocess.run(['bash', '-c', 'source "$1" && lock_chromium_cipd_site',
                                             'fixture', str(common)], env=inherited, pass_fds=(reader.fileno(),),
                                            capture_output=True, timeout=10)
                    self.assertNotEqual(denied.returncode, 0)
                    self.assertIn(b'exclusive inherited', denied.stderr)
                    fcntl.flock(inventory, fcntl.LOCK_UN)
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(writer, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.flock(inventory, fcntl.LOCK_SH)
                package = subprocess.run(['bash', str(common.with_name('package-android.sh'))],
                                         env=env, capture_output=True, timeout=10)
                self.assertNotEqual(package.returncode, 0)
                self.assertIn(b'OUT_DIR must be an existing real directory', package.stderr)
            fcntl.flock(writer, fcntl.LOCK_EX)
            self.assertNotEqual(subprocess.run(args, env=env, capture_output=True, timeout=10).returncode, 0)
            subprocess.run(args, env={**env, 'AEGIS_CHROMIUM_SITE_LOCK_FD': str(writer.fileno())},
                           pass_fds=(writer.fileno(),), check=True, capture_output=True, timeout=10)
            with lock.open('r') as probe, self.assertRaises(BlockingIOError):
                fcntl.flock(probe, fcntl.LOCK_SH | fcntl.LOCK_NB)

    @unittest.skipUnless(os.name == 'posix', 'POSIX site locking')
    def test_package_prioritizes_the_configured_checkout_inode(self):
        import fcntl

        package = Path(__file__).resolve().parents[1] / 'package-android.sh'
        configured = self.job / 'registered'
        configured.mkdir()
        mount_parent = self.job / 'mounts'
        mount_parent.mkdir()
        # A second path to the same directory models a bind mount without
        # requiring mount privileges. The packaging source is a real directory.
        with (configured / '.aegis-cipd.lock').open('w+') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            for name in ('src', 'src.next'):
                mounted = mount_parent / name
                mounted.mkdir()
                (configured / name).symlink_to(mounted, target_is_directory=True)
                for marker in (False, True):
                    with self.subTest(name=name, marker=marker):
                        if marker:
                            (mount_parent / '.gclient').touch()
                        else:
                            (mount_parent / '.gclient').unlink(missing_ok=True)
                        result = subprocess.run(['bash', str(package)], capture_output=True, timeout=15,
                                                env={**os.environ, 'CHROMIUM_ROOT': str(configured),
                                                     'CHROMIUM_SRC': str(mounted)})
                        self.assertNotEqual(result.returncode, 0)
                        self.assertIn(b'Another Chromium sync or CIPD verification', result.stderr)
                        self.assertFalse((mount_parent / '.aegis-cipd.lock').exists())

    @unittest.skipUnless(os.name == 'posix', 'POSIX site lock')
    def test_sync_and_rotation_observe_delivery_reservations_between_jobs(self):
        config, enable = self.migration_fixture()
        config.write_text("solutions = [{'name': 'src'}]\n")
        scripts = Path(cipd.__file__).resolve().parents[1]
        out = self.source / 'out/AegisAndroidDelivery-41-1'
        out.mkdir(parents=True)
        (out / '.aegis-producer').write_text('41\n' + 'a' * 40 + '\n')
        before = config.read_bytes()
        result = enable(check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b'delivery run 41', result.stderr)
        self.assertEqual(config.read_bytes(), before)
        env = {**os.environ, 'CHROMIUM_ROOT': str(self.site), 'PATH': str(self.job) + os.pathsep + os.environ['PATH']}
        rotation = subprocess.run(['bash', str(scripts / 'rotate-android-checkout.sh')], env=env,
                                  capture_output=True, timeout=15)
        self.assertNotEqual(rotation.returncode, 0)
        self.assertIn(b'delivery run 41', rotation.stderr)
        with cipd.read_site(self.site):
            self.assertEqual(self.deps.read_bytes(), self.git('show', 'HEAD:DEPS').encode())

    @unittest.skipUnless(os.name == 'posix', 'Linux build fixture')
    def test_build_keeps_physical_paths_when_the_root_alias_changes(self):
        scripts = Path(cipd.__file__).resolve().parents[1]
        self.source.chmod(0o755)
        (self.site / '.aegis-cipd.lock').chmod(0o644)
        alias, replacement = self.job / 'active', self.job / 'replacement'
        replacement.mkdir()
        alias.symlink_to(self.site, target_is_directory=True)
        (self.site / '.gclient').write_text("target_os = ['android']\n")
        tools = self.job / 'bin'
        tools.mkdir()
        programs = {
            'uname': 'case "$1" in -s) echo Linux;; -m) echo x86_64;; esac',
            'python3': '''case "$1" in */verify-build-source.py)
"$REAL_PYTHON" -c 'import os; os.symlink(os.environ["NEXT_SITE"], os.environ["ROOT_ALIAS"]+".next"); os.replace(os.environ["ROOT_ALIAS"]+".next", os.environ["ROOT_ALIAS"])'
printf '%s\\n' "$3" > "$PROBE"
exit 71;; esac
exec "$REAL_PYTHON" "$@"''',
        }
        # Swap the alias after admission and inspect the verifier's physical input.
        for name, body in programs.items():
            path = tools / name
            path.write_text('#!/bin/sh\n' + body + '\n')
            path.chmod(0o755)
        probe = self.job / 'source-used'
        env = {**os.environ, 'PATH': str(tools) + os.pathsep + os.environ['PATH'],
               'CHROMIUM_ROOT': str(alias), 'ROOT_ALIAS': str(alias), 'NEXT_SITE': str(replacement),
               'REAL_PYTHON': sys.executable, 'PROBE': str(probe),
               'AEGIS_ANDROID_MIN_FREE_GB': '0'}
        run = subprocess.run(['bash', str(scripts / 'build-android.sh')], env=env, capture_output=True, timeout=15)
        self.assertEqual(run.returncode, 71, run.stderr)
        self.assertEqual(alias.resolve(), replacement)
        self.assertEqual(Path(probe.read_text().strip()), self.source)

    @unittest.skipUnless(os.name == 'posix', 'Linux legacy site fixture')
    def test_first_patch_lease_on_a_legacy_gclient_site(self):
        scripts = Path(cipd.__file__).resolve().parents[1]
        self.migration_fixture()
        lock = self.site / '.aegis-cipd.lock'
        env = {**os.environ, 'CHROMIUM_ROOT': str(self.site),
               'PATH': str(self.job) + os.pathsep + os.environ['PATH']}
        for config in ('.gclient', '.gclient.android'):
            with self.subTest(config=config):
                lock.unlink()
                selected = self.site / config
                selected.touch()
                result = subprocess.run(['bash', '-c', 'source "$1" && lock_registered_checkout_for_change',
                                         'fixture', str(scripts / 'common.sh')], env={**env, 'GCLIENT_FILE': config},
                                        capture_output=True, timeout=15)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue(lock.is_file())
                selected.unlink()

        with cipd.read_site(self.site):
            denied = subprocess.run(['bash', str(scripts / 'seed-webui-patch.sh')], env=env,
                                    capture_output=True, timeout=15)
            self.assertNotEqual(denied.returncode, 0)
            self.assertIn(b'holds', denied.stderr)
            self.assertFalse((self.source / 'chrome').exists())

    @unittest.skipUnless(os.name == 'posix', 'POSIX site lock and background process')
    def test_fetch_prepares_proxy_under_lock_without_leasing_it_to_proxy(self):
        import fcntl

        scripts = self.job / 'apps/browser/scripts'
        scripts.mkdir(parents=True)
        source_scripts = Path(cipd.__file__).resolve().parents[1]
        for script in ('fetch-chromium.sh', 'fetch-chromium-detached.sh', 'common.sh',
                       'rotate-android-checkout.sh', 'build-android.sh', 'package-android.sh',
                       'release-contract.py', 'macos_sparkle.py', 'android_version.py', 'verify-build-source.py'):
            shutil.copy(source_scripts / script, scripts / script)
        (scripts / 'ci').mkdir()
        for module in ('android_apk.py', 'android_cipd.py', 'candidate.py', 'gclient_sync.py'):
            shutil.copy(source_scripts / 'ci' / module, scripts / 'ci')
        with self.deps.open('a') as stream:
            stream.write('\n# infra/3pp/tools/gperf/${{platform}}\n')
        self.git('add', '--', 'DEPS')
        self.commit()
        expected_deps = self.deps.read_bytes()
        (scripts.parent / 'CHROMIUM_COMMIT').write_text(self.git('rev-parse', 'HEAD'))
        (scripts.parent / 'CHROMIUM_VERSION').write_text('158')
        tools = self.job / 'depot_tools'
        tools.mkdir()
        (tools / 'cipd_client_version').write_text('fixture-cipd-pin\n')
        (tools / 'vpython.toml').touch()
        (tools / 'detect_host_arch.py').write_text(
            "import os\ndef HostArch():\n    return os.environ.get('TEST_VPYTHON_ARCH', os.environ.get('TEST_GCLIENT_ARCH', 'x64'))\n")
        (tools / 'gclient.py').write_text("""from contextlib import contextmanager
import json
import os
from pathlib import Path
from types import SimpleNamespace

@contextmanager
def print_notice_and_exit():
    yield
    raise SystemExit(0)

metrics = SimpleNamespace(collector=SimpleNamespace(print_notice_and_exit=print_notice_and_exit))
class GcsDependency:
    def _MaybeExtractArtifact(self):
        pass
class Dependency:
    root = SimpleNamespace(root_dir=os.getcwd())
    target_os = json.loads(os.environ.get('TEST_PARSED_TARGET_OS', '[]'))
    def get_vars(self):
        return {'checkout_android': 'android' in self.target_os}
    def _deps_to_objects(self, deps, use_relative_paths):
        return []

def main(args):
    if args[0] == 'sync' and (failures := os.environ.get('TEST_GCLIENT_RETURN_ERROR')):
        with Path(failures).open('a') as stream:
            print('sync', file=stream)
        return 1
    if trace := os.environ.get('TEST_GCLIENT_INSTALLATION_TRACE'):
        with Path(trace).open('a') as stream:
            print(Path(__file__).resolve().parent, args[0], sep='\\t', file=stream)
    graph = json.loads(Path(os.environ['TEST_DEP_GRAPH']).read_text()) if os.environ.get('TEST_DEP_GRAPH') else {}
    Dependency()._deps_to_objects(graph, False)
    os.execvp('gclient', ['gclient', *args])
""")
        run_vpython = 'test "$1" = -vpython-spec && test -f "$2" || exit 9\nshift 2\nexec python3 -S "$@"'
        wrappers = self.job / 'wrappers'
        wrappers.mkdir()
        for program, body in (
            ('uname', 'if [ "$1" = -s ]; then echo "${TEST_SYNC_OS:-Linux}"; else echo "${TEST_SYNC_HOST:-aarch64}"; fi'),
            ('vpython3', run_vpython),
            ('cipd', """test "$1" = expand-package-name || exit 5
test "$2" = 'infra/3pp/tools/gperf/${platform}' || exit 6
test "$(cat "$DEPOT_TOOLS_DIR/cipd_client_version")" = fixture-cipd-pin || exit 10
printf 'infra/3pp/tools/gperf/%s\\n' "${TEST_SYNC_CIPD_PLATFORM:-linux-amd64}"
"""),
            ('sleep', 'if [ "$1" != 15 ]; then exec /bin/sleep "$@"; fi'),
            ('gclient', """test "${TEST_GCLIENT_SELECTED:-0}" = 1 || exit 4
if [ -n "${TEST_PROXY_ENDPOINT:-}" ]; then
  test "$VPYTHON_AR_URL" = "$(cat "$TEST_PROXY_ENDPOINT")" || exit 17
fi
if [ "$1" = getdep ]; then
  test "$2" = --var=aegis_sync_host && test "$GCLIENT_FILE" = .gclient || exit 5
  test "$PWD" != "$CHROMIUM_ROOT" || exit 6
  grep -Fq "Var('host_cpu')" DEPS || exit 7
  if [ -n "${TEST_REPLACE_SRC:-}" ]; then
    python3 -ISB -c 'import os, sys
src = sys.argv[1]
os.rename(src, src + ".original")
os.symlink(sys.argv[2], src)' "$CHROMIUM_ROOT/src" "$TEST_REPLACE_SRC"
  fi
  if [ -n "${TEST_REPLACE_SITE:-}" ]; then
    python3 -ISB -c 'import os, sys
site = sys.argv[1]
os.rename(site, site + ".retired")
os.rename(site + ".next", site)' "$TEST_REPLACE_SITE"
  fi
  if [ -n "${TEST_MOVE_ALIAS:-}" ]; then
    python3 -ISB -c 'import os, sys; os.replace(sys.argv[1] + ".next", sys.argv[1])' "$TEST_MOVE_ALIAS"
  fi
  if [ -n "${TEST_PROBE_ATTEMPTS:-}" ]; then
    printf '%s\\n' probe >> "$TEST_PROBE_ATTEMPTS"
    if [ "$(wc -l < "$TEST_PROBE_ATTEMPTS")" -eq 1 ]; then
      printf '%s\\n' 'cold gclient bootstrap failed'
      exit 3
    fi
  fi
  case "${TEST_SYNC_CIPD_PLATFORM:-linux-amd64}" in
    linux-amd64) test "$AEGIS_VPYTHON_WHEEL_ARCH" = x86_64 || exit 7 ;;
    linux-arm64) test "$AEGIS_VPYTHON_WHEEL_ARCH" = aarch64 || exit 8 ;;
    *) exit 9 ;;
  esac
  printf '%s\\n' "${TEST_GCLIENT_ARCH:-x64}"
  exit
fi
test "$PWD" = "$CHROMIUM_ROOT" || exit 3
if [ "$1" = getconfig ]; then
  if [ -n "${TEST_CONFIG_ATTEMPTS:-}" ]; then
    echo config >> "$TEST_CONFIG_ATTEMPTS"
    test "$(wc -l < "$TEST_CONFIG_ATTEMPTS")" -gt 1 || exit 18
  fi
  # Stand in for depot_tools' data parser for these literal assignments.
  exec python3 -ISB - "$GCLIENT_FILE" <<'CONFIG'
import ast, json, os, sys
from pathlib import Path
config = Path(sys.argv[1])
tree = ast.parse(config.read_bytes())
print(json.dumps({s.targets[0].id: ast.literal_eval(s.value) for s in tree.body}))
if marker := os.environ.get('TEST_AFTER_CLASSIFICATION'):
    Path(marker).touch()
    if os.environ['TEST_CONFIG_CHANGE'] == 'remove':
        config.rename('saved-config')
    else:
        config.write_text(config.read_text() + '# changed after classification')
CONFIG
fi
test "$1" = sync || exit 1
if [ -n "$TEST_SYNC_ENTERED" ]; then touch "$TEST_SYNC_ENTERED"; fi
if [ -n "${TEST_EXPECTED_PIN:-}" ]; then
  case " $* " in *" --revision src@$TEST_EXPECTED_PIN "*) ;; *) exit 13 ;; esac
fi
test "$GCLIENT_FILE" = .gclient-other || exit 11
case " $* " in *" --gclientfile"*) exit 2 ;; esac
test -f "$GCLIENT_FILE" || exit 12
if [ "${TEST_SYNC_OS:-Linux}" = Darwin ]; then exit 0; fi
exec python3 -ISB - "$CHROMIUM_ROOT/.aegis-cipd.lock" <<'PYTHON'
import fcntl, os, sys, time
from pathlib import Path

with open(sys.argv[1]) as fd:
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        pass
    else:
        sys.exit("fetch lost its lock during gclient sync")
if wait := os.environ.get("TEST_SYNC_WAIT"):
    marker = Path(wait)
    marker.touch()
    deadline = time.monotonic() + 30
    while not marker.with_suffix(".release").exists():
        if time.monotonic() >= deadline:
            sys.exit("timed out waiting for fixture sync release")
        time.sleep(0.02)
PYTHON"""),
        ):
            executable = (wrappers if program == 'vpython3' else tools) / program
            executable.write_text('#!/bin/sh\n' + body + '\n')
            executable.chmod(0o755)
        native = tools / 'vpython3'
        native.write_text('#!/bin/sh\n' + run_vpython + '\n')
        native.chmod(0o755)
        launcher = wrappers / 'gclient'
        launcher.write_text('#!/bin/sh\nexport TEST_GCLIENT_SELECTED=1\nexec "$TEST_REAL_GCLIENT" "$@"\n')
        launcher.chmod(0o755)
        self.git('remote', 'add', 'origin', 'https://example.invalid/src')
        (scripts / 'fix-vpython-network.sh').write_text(
            'if [[ -n "${TEST_WHEEL_PREPARATIONS:-}" ]]; then echo prepared >> "$TEST_WHEEL_PREPARATIONS"; fi\n'
            'if [[ -n "${TEST_PROXY_ENDPOINT:-}" ]]; then\n'
            '  export VPYTHON_AR_URL="http://127.0.0.1:$((18000 + $(wc -l < "$TEST_WHEEL_PREPARATIONS")))/simple/"\n'
            '  echo "$VPYTHON_AR_URL" > "$TEST_PROXY_ENDPOINT"\nfi\n'
            'if [[ ! -f "$CHROMIUM_ROOT/proxy.pid" ]]; then\n'
            '  cat < "$TEST_PROXY_LIFETIME" >/dev/null 2>&1 &\n'
            '  echo "$!" > "$CHROMIUM_ROOT/proxy.pid"\nfi\n')
        proxy = self.site / 'proxy.pid'
        fixture_url = 'https://example.invalid/src'
        env = {**os.environ, 'CHROMIUM_ROOT': str(self.site), 'DEPOT_TOOLS_DIR': str(tools),
               'CHROMIUM_SRC_URL': fixture_url,
               'HOME': str(self.job), 'GCLIENT_FILE': '.gclient-other',
               'TEST_REAL_GCLIENT': str(tools / 'gclient'),
               'PATH': os.pathsep.join((str(wrappers), str(tools), os.environ['PATH']))}
        selected = self.site / '.gclient-other'
        desktop = f"solutions = {[{'name': 'src', 'url': fixture_url}]!r}\n"
        selected.write_text(desktop)
        (self.site / '.gclient').write_text(desktop + "target_os = ['android']\n")
        unsupported = self.job / 'unsupported-site'
        result = subprocess.run(['bash', str(scripts / 'fetch-chromium.sh')],
                                env={**env, 'CHROMIUM_ROOT': str(unsupported), 'TEST_SYNC_HOST': 'i686'},
                                capture_output=True, timeout=30)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b'Unsupported Linux Chromium sync host: i686', result.stderr)
        self.assertFalse(unsupported.exists())
        self.assertFalse((scripts.parent / '.chromium-root').exists())

        lock = self.site / '.aegis-cipd.lock'
        # Keep the fake proxy alive until the test exits, independent of host load.
        lifetime = self.job / 'proxy-lifetime'
        os.mkfifo(lifetime)
        env['TEST_PROXY_LIFETIME'] = str(lifetime)
        control = os.open(lifetime, os.O_RDWR | os.O_NONBLOCK)
        try:
            with lock.open('a+') as handle:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                for script in ('fetch-chromium.sh', 'fetch-chromium-detached.sh'):
                    result = subprocess.run(['bash', str(scripts / script)], env=env, capture_output=True, timeout=30)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertFalse(proxy.exists())
                fcntl.flock(handle, fcntl.LOCK_UN)
                with lock.open('r+') as inherited, os.fdopen(fcntl.fcntl(inherited, fcntl.F_DUPFD, 16), 'r+') as high:
                    fcntl.flock(high, fcntl.LOCK_EX)
                    subprocess.run(['bash', str(scripts / 'fetch-chromium-detached.sh')], check=True,
                                   env={**env, 'AEGIS_CHROMIUM_SITE_LOCK_FD': str(high.fileno())},
                                   pass_fds=(high.fileno(),), capture_output=True, timeout=30)
                os.kill(int(proxy.read_text()), 0)
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(handle, fcntl.LOCK_UN)
                self.assertEqual(self.deps.read_bytes(), expected_deps)
                self.assertEqual(self.git('ls-files', '-v', 'DEPS'), 'H DEPS')
                shutil.copy(tools / 'uname', wrappers / 'uname')
                relative = {**env, 'DEPOT_TOOLS_DIR': './depot_tools', 'GCLIENT_MAX_ATTEMPTS': '1',
                            'PATH': os.pathsep.join(('./wrappers', os.environ['PATH']))}
                result = subprocess.run(['bash', str(scripts / 'fetch-chromium.sh')],
                                        cwd=self.job, env=relative, capture_output=True, timeout=30)
                self.assertEqual(result.returncode, 0, result.stderr)
                command = ['bash', str(scripts / 'fetch-chromium.sh'), '--sync-only']
                failures = self.job / 'sync-attempts'
                marker = scripts.parent / 'checkout-path'
                previous = marker.stat().st_mtime_ns if marker.exists() else None
                denied = subprocess.run(command, capture_output=True, timeout=30,
                                        env={**env, 'TEST_GCLIENT_RETURN_ERROR': str(failures),
                                             'GCLIENT_MAX_ATTEMPTS': '2'})
                self.assertNotEqual(denied.returncode, 0, denied.stderr)
                self.assertEqual(failures.read_text().splitlines(), ['sync', 'sync'])
                self.assertEqual(marker.stat().st_mtime_ns if marker.exists() else None, previous)
                other_tools = shutil.copytree(tools, self.job / 'second-tools')
                (other_tools / 'gclient.py').write_text("raise RuntimeError('unused fallback installation')\n")
                for path_only in (True, False):
                    trace = self.job / f'installations-{path_only}'
                    selected_env = {**env, 'GCLIENT_MAX_ATTEMPTS': '1',
                                    'TEST_GCLIENT_INSTALLATION_TRACE': str(trace)}
                    if path_only:
                        selected_env.pop('DEPOT_TOOLS_DIR')
                        selected_env['HOME'] = str(self.job / 'empty-home')
                    else:
                        selected_env['DEPOT_TOOLS_DIR'] = str(other_tools)
                    result = subprocess.run(command, env=selected_env, capture_output=True, timeout=30)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    calls = [line.split('\t') for line in trace.read_text().splitlines()]
                    self.assertEqual({program for _, program in calls}, {'getdep', 'getconfig', 'sync'})
                    self.assertEqual({root for root, _ in calls}, {str(tools)})
                mac = subprocess.run(command, env={**env, 'TEST_SYNC_OS': 'Darwin', 'TEST_GCLIENT_SELECTED': '1'},
                                     capture_output=True, timeout=30)
                self.assertEqual(mac.returncode, 0, mac.stderr)
                alias = self.job / 'current-site'
                alias.symlink_to(self.site, target_is_directory=True)
                other_site = self.job / 'other-site'
                other_site.mkdir()
                alias.with_suffix('.next').symlink_to(other_site, target_is_directory=True)
                marker = scripts.parent / '.chromium-root'
                marker.write_text(f'{other_site}\n')
                desktop_pin = (scripts.parent / 'CHROMIUM_COMMIT').read_text().strip()
                moved = subprocess.run(command, env={**env, 'CHROMIUM_ROOT': str(alias),
                                                      'TEST_MOVE_ALIAS': str(alias), 'TEST_EXPECTED_PIN': desktop_pin,
                                                      'GCLIENT_MAX_ATTEMPTS': '1'},
                                       capture_output=True, timeout=30)
                self.assertEqual(moved.returncode, 0, moved.stderr)
                self.assertIn(f'Chromium tree ready at {self.source}\n'.encode(), moved.stdout)
                self.assertEqual(self.git('rev-parse', 'HEAD'), desktop_pin)
                self.assertEqual(alias.resolve(), other_site)
                self.assertEqual(list(other_site.iterdir()), [])
                self.assertEqual(marker.read_text(), f'{other_site}\n')

                moving_site = self.job / 'moving-site'
                moving_site.mkdir()
                subprocess.run(['git', 'init', '-q', str(moving_site / 'src')], check=True)
                (moving_site / '.gclient-other').write_text(desktop)
                (moving_site / 'proxy.pid').touch()
                replacement = moving_site.with_suffix('.next')
                replacement.mkdir()
                replacement_lock = replacement / '.aegis-cipd.lock'
                with replacement_lock.open('a+') as replacement_handle:
                    fcntl.flock(replacement_handle, fcntl.LOCK_EX)
                    swapped = subprocess.run(command, env={**env, 'CHROMIUM_ROOT': str(moving_site),
                                             'TEST_REPLACE_SITE': str(moving_site), 'GCLIENT_MAX_ATTEMPTS': '1'},
                                             capture_output=True, timeout=30)
                    self.assertNotEqual(swapped.returncode, 0)
                    self.assertIn(b'site or sync lock was replaced', swapped.stderr)
                    self.assertEqual([child.name for child in moving_site.iterdir()], ['.aegis-cipd.lock'])

                changed_src = self.job / 'changing-src'
                changed_src.mkdir()
                subprocess.run(['git', 'init', '-q', str(changed_src / 'src')], check=True)
                (changed_src / '.gclient-other').write_text(desktop)
                (changed_src / 'proxy.pid').touch()
                other_src = self.job / 'separate-src'
                other_src.mkdir()
                redirected = subprocess.run(command, env={**env, 'CHROMIUM_ROOT': str(changed_src),
                                            'TEST_REPLACE_SRC': str(other_src), 'GCLIENT_MAX_ATTEMPTS': '1'},
                                            capture_output=True, timeout=30)
                self.assertNotEqual(redirected.returncode, 0)
                self.assertIn(b'src directory was replaced', redirected.stderr)
                self.assertEqual(list(other_src.iterdir()), [])
                for change in ('remove', 'edit'):
                    after = self.job / ('classified-' + change)
                    synced = self.job / ('synced-' + change)
                    changed = subprocess.run(command, env={**env, 'TEST_AFTER_CLASSIFICATION': str(after),
                                             'TEST_CONFIG_CHANGE': change, 'TEST_SYNC_WAIT': str(synced),
                                             'GCLIENT_MAX_ATTEMPTS': '1'}, capture_output=True, timeout=30)
                    self.assertNotEqual(changed.returncode, 0)
                    self.assertIn(b'gclient configuration changed during sync', changed.stderr)
                    self.assertFalse(synced.exists())
                    selected.write_text(desktop)

                # A second evaluation must not depend on mutable files outside the selected config.
                settings = self.site / 'local-targets'
                settings.write_text('android')
                selected.write_text(desktop + "target_os = [open('local-targets').read()]\n")
                dynamic = subprocess.run(command, env={**env, 'GCLIENT_MAX_ATTEMPTS': '1'},
                                         capture_output=True, timeout=30)
                self.assertNotEqual(dynamic.returncode, 0)
                self.assertIn(b'data-only gclient configuration', dynamic.stderr)
                selected.write_text(desktop)

                # Seed a distinct Android commit and tag in an offline mirror.
                mirror = self.job / 'chromium-mirror'
                subprocess.run(['git', 'clone', '-q', str(self.source), str(mirror)], check=True)
                product = scripts.parent
                git_identity = ['git', '-c', 'user.name=Fixture', '-c', 'user.email=test@example.invalid',
                                '-c', 'commit.gpgSign=false']
                subprocess.run([*git_identity, '-C', str(mirror), 'commit', '-q', '--allow-empty',
                                '-m', 'Android Chromium pin'], check=True)
                android_commit = cipd.run_tool(['git', '-C', str(mirror), 'rev-parse', 'HEAD']).strip()
                android_version = '158.0.8127.92'
                subprocess.run(['git', '-C', str(mirror), 'tag', android_version], check=True)
                pins = product / 'ci-pins/android.json'
                pins.parent.mkdir()
                pins.write_text(json.dumps({'commit': android_commit, 'version': android_version,
                                            'patchDirectory': 'patches-android'}))
                (product / 'args').mkdir()
                (product / 'args/aegis-android.gn').write_text(
                    'android_override_version_name = "Ver 7.5 (346)"\n'
                    'android_override_version_code = "2007000346"\n', encoding='utf-8')
                android_patches = product / 'patches-android'
                android_patches.mkdir()
                (android_patches / 'series').write_text('0001-fixture-version.patch\n', encoding='utf-8')
                (android_patches / '0001-fixture-version.patch').write_text(
                    'diff --git a/chrome/browser/ui/webui/help/aegis_github_update.h '
                    'b/chrome/browser/ui/webui/help/aegis_github_update.h\n'
                    'new file mode 100644\n'
                    '--- /dev/null\n'
                    '+++ b/chrome/browser/ui/webui/help/aegis_github_update.h\n'
                    '@@ -0,0 +1,2 @@\n'
                    '+inline constexpr char kProductVersion[] = "7.5.0.346";\n'
                    '+inline constexpr char kProductVersionLabel[] = "Ver 7.5 (346)";\n', encoding='utf-8')
                subprocess.run(['git', 'init', '-q', str(product)], check=True)
                subprocess.run(['git', '-C', str(product), 'add', 'ci-pins/android.json',
                                'args/aegis-android.gn', 'patches-android'], check=True)
                subprocess.run([*git_identity, '-C', str(product), 'commit', '-qm', 'Pin Android'], check=True)
                pins.write_text('{}')
                cold = self.job / 'cold-android'
                cold.mkdir()
                mirror_solution = {'name': 'src', 'url': mirror.as_uri() + '@refs/heads/fixture',
                                   'protocol_override': 'https'}
                config = cold / '.gclient-other'
                (cold / 'proxy.pid').touch()  # The wheel setup is stubbed for this fixture.
                cold_env = {**env, 'CHROMIUM_ROOT': str(cold), 'CHROMIUM_SRC_URL': mirror.as_uri(),
                            'GCLIENT_MAX_ATTEMPTS': '1', 'FETCH_MAX_ATTEMPTS': '1', 'GIT_ALLOW_PROTOCOL': 'file'}
                for managed in (True, False):
                    solution = {**mirror_solution, 'managed': managed}
                    config.write_text(f"solutions = {[solution]!r}\ntarget_os = ['android']\n")
                    mismatch = subprocess.run(command[:-1], env={**cold_env, 'CHROMIUM_SRC_URL': self.source.as_uri()},
                                              capture_output=True, timeout=30)
                    self.assertNotEqual(mismatch.returncode, 0)
                    self.assertIn(b'CHROMIUM_SRC_URL', mismatch.stderr)
                    self.assertFalse((cold / 'src').exists())
                bootstrap = subprocess.run(command[:-1], env={**cold_env, 'TEST_EXPECTED_PIN': android_commit},
                                           capture_output=True, timeout=30)
                self.assertEqual(bootstrap.returncode, 0, bootstrap.stderr + bootstrap.stdout)
                self.assertEqual(cipd.run_tool(['git', '-C', str(cold / 'src'), 'remote', 'get-url', 'origin']).strip(),
                                 mirror.as_uri())
                self.assertEqual(cipd.run_tool(['git', '-C', str(cold / 'src'), 'rev-parse', 'HEAD']).strip(),
                                 android_commit)
                self.assertIn(b'android.md#verify-cipd-tool-payloads', bootstrap.stdout)
                self.assertNotIn(b'pnpm --filter @gcsa-aegis/browser apply-patches', bootstrap.stdout)
                self.check_android_pin_transitions(cold, cold_env, command,
                                                   (product / 'CHROMIUM_COMMIT').read_text(),
                                                   android_commit, expected_deps)
                # Fetch reads the committed pin, but packaging reads the working-tree copy.
                subprocess.run(['git', '-C', str(product), 'restore', '--worktree', '--', 'ci-pins/android.json'],
                               check=True)
                native = {**env, 'TEST_GCLIENT_ARCH': 'arm64', 'TEST_SYNC_CIPD_PLATFORM': 'linux-arm64',
                          'GCLIENT_MAX_ATTEMPTS': '1'}
                override = {'name': 'src', 'url': fixture_url, 'custom_vars': {'checkout_android': True}}
                for config in (desktop + "target_os = ['android']\n", f"solutions = {[override]!r}\n"):
                    selected.write_text(config)
                    marker = scripts.parent / '.chromium-root'
                    marker.unlink(missing_ok=True)
                    denied = subprocess.run(command, env=native, capture_output=True, timeout=30)
                    self.assertNotEqual(denied.returncode, 0)
                    self.assertIn(b'Android sync requires Linux x64 gclient and CIPD', denied.stderr)
                    self.assertFalse(marker.exists())
                    self.assertEqual(self.deps.read_bytes(), expected_deps)
                    self.assertEqual(self.git('ls-files', '-v', 'DEPS'), 'H DEPS')
                selected.write_text(desktop)
                canonical = subprocess.run(command, env=native, capture_output=True, timeout=30)
                self.assertNotEqual(canonical.returncode, 0)
                self.assertIn(b'Android sync requires Linux x64 gclient and CIPD', canonical.stderr)
                self.assertFalse(marker.exists())
                (self.site / '.gclient').write_text(desktop)
                self.check_selected_config_baseline(command, native, selected, desktop)
                allowed = subprocess.run(command, env=native, capture_output=True, timeout=30)
                self.assertEqual(allowed.returncode, 0, allowed.stderr)
                self.assertEqual(self.git('ls-files', '-v', 'DEPS'), 'S DEPS')
                for host in ('aarch64', 'amd64'):
                    with self.subTest(host=host):
                        self.deps.write_bytes(expected_deps.replace(b'gperf/${{platform}}', b'gperf/linux-amd64'))
                        self.git('update-index', '--skip-worktree', '--', 'DEPS')
                        attempts = self.job / f'probe-{host}'
                        preparations = self.job / f'wheel-preparations-{host}'
                        probe_env = {**env, 'TEST_SYNC_HOST': host, 'TEST_PROBE_ATTEMPTS': str(attempts),
                                     'TEST_WHEEL_PREPARATIONS': str(preparations),
                                     'GCLIENT_MAX_ATTEMPTS': '2'}
                        command = ['bash', str(scripts / 'fetch-chromium.sh')]
                        result = subprocess.run(command, env={**probe_env, 'GCLIENT_MAX_ATTEMPTS': '1'},
                                                capture_output=True, timeout=30)
                        self.assertNotEqual(result.returncode, 0)
                        self.assertIn(b'gclient host probe failed after 1 attempts', result.stderr)
                        self.assertIn(b'cold gclient bootstrap failed', result.stderr)
                        self.assertIn(b'gperf/linux-amd64', self.deps.read_bytes())
                        self.assertEqual(self.git('ls-files', '-v', 'DEPS'), 'S DEPS')
                        self.assertEqual(attempts.read_text().splitlines(), ['probe'])
                        self.assertEqual(preparations.read_text().splitlines(), ['prepared'])
                        attempts.unlink()
                        preparations.unlink()
                        mixed = subprocess.run(command,
                                               env={**env, 'TEST_SYNC_HOST': host,
                                                    'TEST_SYNC_CIPD_PLATFORM': 'linux-arm64'},
                                               capture_output=True, timeout=30)
                        self.assertNotEqual(mixed.returncode, 0)
                        expected = (b'gclient vpython and CIPD must use the same Linux architecture'
                                    if host == 'aarch64' else b'Unsupported CIPD platform for this Linux host')
                        self.assertIn(expected, mixed.stderr)
                        self.assertIn(b'gperf/linux-amd64', self.deps.read_bytes())
                        self.assertEqual(self.git('ls-files', '-v', 'DEPS'), 'S DEPS')
                        if host == 'amd64':
                            thin = subprocess.run(command,
                                                  env={**env, 'TEST_SYNC_HOST': host, 'GCLIENT_MAX_ATTEMPTS': '1',
                                                       'TEST_GCLIENT_ARCH': 'x86'},
                                                  capture_output=True, timeout=30)
                            self.assertNotEqual(thin.returncode, 0)
                            self.assertIn(b'requires a 64-bit x64 or ARM64 gclient runtime: x86', thin.stderr)
                            self.assertEqual(self.git('ls-files', '-v', 'DEPS'), 'S DEPS')
                        result = subprocess.run(['bash', str(scripts / 'fetch-chromium.sh')],
                                                env=probe_env, capture_output=True, timeout=30)
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertIn(b'cold gclient bootstrap failed', result.stderr)
                        self.assertEqual(attempts.read_text().splitlines(), ['probe', 'probe'])
                        self.assertEqual(preparations.read_text().splitlines(), ['prepared', 'prepared'])
                        self.assertEqual(self.deps.read_bytes(), expected_deps)
                        self.assertEqual(self.git('ls-files', '-v', 'DEPS'), 'H DEPS')

                endpoint = self.job / 'auto-port'
                wheel_preparations = self.job / 'proxy-replacements'
                refresh = {**env, 'TEST_PROBE_ATTEMPTS': str(self.job / 'retry-host-probe'),
                           'TEST_CONFIG_ATTEMPTS': str(self.job / 'retry-config-probe'),
                           'TEST_PROXY_ENDPOINT': str(endpoint), 'TEST_WHEEL_PREPARATIONS': str(wheel_preparations),
                           'AEGIS_RESTART_PYPI_PROXY': '1', 'GCLIENT_MAX_ATTEMPTS': '2'}
                completed = subprocess.run(command, env=refresh, capture_output=True, timeout=30)
                self.assertEqual(completed.returncode, 0, completed.stderr)
                self.assertEqual(endpoint.read_text().strip(), 'http://127.0.0.1:18003/simple/')

                # An abruptly stopped fetch parent must leave the lock owned
                # by the active gclient, but the persistent proxy never owns it.
                marker = self.job / 'sync-started'
                release = marker.with_suffix('.release')
                successor = self.site / 'src.next'
                subprocess.run(['git', 'init', '-q', str(successor)], check=True)
                (successor / 'fixture-marker').write_text('prepared checkout')
                subprocess.run(['git', '-C', str(successor), 'add', 'fixture-marker'], check=True)
                subprocess.run([*git_identity, '-C', str(successor), 'commit', '-qm', 'Prepared checkout'], check=True)
                before = self.source.stat(), successor.stat()
                original_lock = lock.lstat()
                lock_contents = lock.read_bytes()
                proxy_pid = proxy.read_bytes()
                artifacts = self.job / 'contended-artifacts'
                artifacts.mkdir()
                fetch = subprocess.Popen(['bash', str(scripts / 'fetch-chromium.sh')],
                                         env={**env, 'TEST_SYNC_WAIT': str(marker)},
                                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                try:
                    deadline = time.monotonic() + 20
                    while not marker.exists() and fetch.poll() is None and time.monotonic() < deadline:
                        time.sleep(0.02)
                    self.assertTrue(marker.exists(), 'gclient did not start')
                    for entry, site, source, reported_lock in (
                        ('rotate-android-checkout.sh', self.site, self.source, f'./{lock.name}'),
                        ('build-android.sh', self.site, self.source, lock),
                        ('package-android.sh', self.site, self.source, lock),
                        ('package-android.sh', other_site, self.source, lock),
                        ('package-android.sh', other_site, successor, lock),
                    ):
                        with self.subTest(command=entry, site=site, source=source):
                            denied = subprocess.run(
                                ['bash', str(scripts / entry)], capture_output=True, timeout=15,
                                env={**env, 'AEGIS_ANDROID_ALLOW_ARM64_HOST': '1', 'CHROMIUM_ROOT': str(site),
                                     'CHROMIUM_SRC': str(source), 'OUT_DIR': str(source / 'out/AegisAndroid'),
                                     'DIST_DIR': str(artifacts / 'dist'), 'TMPDIR': str(artifacts)})
                            self.assertEqual(denied.returncode, 1, denied.stdout + denied.stderr)
                            expected = os.fsencode(f'Another Chromium sync or CIPD verification holds {reported_lock}')
                            self.assertEqual(denied.stderr.splitlines()[-1:], [expected], denied.stderr)
                    current_lock = lock.lstat()
                    self.assertTrue(os.path.samestat(original_lock, current_lock))
                    self.assertEqual((current_lock.st_uid, current_lock.st_gid, current_lock.st_mode),
                                     (original_lock.st_uid, original_lock.st_gid, original_lock.st_mode))
                    self.assertEqual(lock.read_bytes(), lock_contents)
                    self.assertEqual(proxy.read_bytes(), proxy_pid)
                    self.assertEqual(list(other_site.iterdir()), [])
                    self.assertEqual(list(artifacts.iterdir()), [])
                    for source in (self.source, successor):
                        self.assertFalse(os.path.lexists(source / 'out'), source)
                    self.assertTrue(os.path.samestat(before[0], self.source.stat()))
                    self.assertTrue(os.path.samestat(before[1], successor.stat()))
                    self.assertEqual((successor / 'fixture-marker').read_text(), 'prepared checkout')
                    fetch.kill()
                    fetch.wait(timeout=10)
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                finally:
                    release.touch()
                    if fetch.poll() is None:
                        fetch.kill()
                        fetch.wait(timeout=10)
                os.kill(int(proxy.read_text()), 0)
                deadline = time.monotonic() + 10
                while True:
                    try:
                        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        if time.monotonic() >= deadline:
                            self.fail('finished sync or its persistent proxy retained the site lock')
                        time.sleep(0.02)
                fcntl.flock(handle, fcntl.LOCK_UN)
                if sys.platform == 'linux':
                    (successor / 'v8').symlink_to(self.job, target_is_directory=True)
                    denied = subprocess.run(['bash', str(scripts / 'rotate-android-checkout.sh')],
                                            env=env, capture_output=True, timeout=15)
                    self.assertNotEqual(denied.returncode, 0)
                    self.assertIn(b'physical directory', denied.stderr)
                    self.assertTrue(os.path.samestat(before[0], self.source.stat()))
                    self.assertTrue(os.path.samestat(before[1], successor.stat()))
                    (successor / 'v8').unlink()
                    rotated = subprocess.run(['bash', str(scripts / 'rotate-android-checkout.sh')],
                                             env=env, capture_output=True, timeout=15)
                    self.assertEqual(rotated.returncode, 0, rotated.stderr)
                    self.assertTrue(os.path.samestat(before[0], successor.stat()))
                    self.assertTrue(os.path.samestat(before[1], self.source.stat()))
                    self.assertEqual((self.source / 'fixture-marker').read_text(), 'prepared checkout')
        finally:
            os.close(control)

    def check_selected_config_baseline(self, command, env, selected, original):
        # Change the alternate just as the native ARM probe adds the canonical
        # config to its tracked inputs. Even a valid replacement must be rejected.
        wrapper_dir = self.job / 'config-baseline-fixture'
        wrapper_dir.mkdir()
        wrapper = wrapper_dir / 'python3'
        wrapper.write_text(f'#!{sys.executable}\n' + """import os, sys
from pathlib import Path
stage = ['-ISB', '-', os.environ['CHROMIUM_ROOT'], 'Linux', '1', '.gclient-other', '1']
if sys.argv[1:1 + len(stage)] == stage:
    config = Path('.gclient-other')
    if os.environ['CONFIG_CHANGE'] == 'remove':
        config.unlink()
    else:
        config.write_text(config.read_text() + '# replacement during profile selection\\n')
    Path(__file__).with_name(os.environ['CONFIG_CHANGE'] + '.applied').touch()
os.execv(sys.executable, [sys.executable, *sys.argv[1:]])
""")
        wrapper.chmod(0o755)
        before = self.deps.read_bytes()
        for change in ('remove', 'edit'):
            with self.subTest(change=change):
                result = subprocess.run(command, capture_output=True, timeout=30,
                                        env={**env, 'PATH': str(wrapper_dir) + os.pathsep + env['PATH'],
                                             'CONFIG_CHANGE': change})
                self.assertTrue((wrapper_dir / (change + '.applied')).is_file(), result.stderr)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(b'gclient configuration changed during sync', result.stderr)
                self.assertEqual(self.deps.read_bytes(), before)
                selected.write_text(original)

    def check_android_pin_transitions(self, site, env, command, desktop_commit, android_commit, clean):
        repo = site / 'src'
        deps = repo / 'DEPS'

        def git(*args):
            return cipd.run_tool(['git', '-C', str(repo), *args]).strip()

        def fetch(**settings):
            return subprocess.run(command, env={**env, **settings}, capture_output=True, timeout=30)

        git('fetch', '-q', env['CHROMIUM_SRC_URL'], desktop_commit)
        desktop_config = site / '.gclient-other'
        android_config = desktop_config.read_bytes()
        desktop_config.write_text(f"solutions = {[{'name': 'src', 'url': env['CHROMIUM_SRC_URL']}]!r}\n")
        for staged in (False, True):
            with self.subTest(mac_staged=staged):
                deps.write_bytes(clean + b'\n# desktop edit\n')
                if staged:
                    git('add', '--', 'DEPS')
                    deps.write_bytes(clean)
                result = fetch(TEST_SYNC_OS='Darwin', TEST_GCLIENT_SELECTED='1')
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(b'local changes in src', result.stderr)
                self.assertEqual(git('rev-parse', 'HEAD'), android_commit)
                self.assertEqual(git('show', ':DEPS'), (clean + (b'\n# desktop edit' if staged else b'')).decode().strip())
                git('restore', '--staged', '--worktree', '--', 'DEPS')
        desktop_config.write_bytes(android_config)
        git('checkout', '-q', '--detach', desktop_commit)
        for state in ('unstaged', 'staged', 'deleted'):
            with self.subTest(deps_state=state):
                if state == 'deleted':
                    deps.unlink()
                else:
                    deps.write_bytes(clean + b'\n# local change\n')
                if state == 'staged':
                    git('add', 'DEPS')
                before_index = git('ls-files', '--stage', '--', 'DEPS')
                result = fetch()
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(b'DEPS', result.stderr)
                self.assertEqual(git('rev-parse', 'HEAD'), desktop_commit)
                self.assertEqual(git('ls-files', '--stage', '--', 'DEPS'), before_index)
                if state == 'deleted':
                    self.assertFalse(deps.exists())
                else:
                    self.assertEqual(deps.read_bytes(), clean + b'\n# local change\n')
                git('restore', '--staged', '--worktree', '--', 'DEPS')

        deps.write_bytes(clean.replace(b'gperf/${{platform}}', b'gperf/linux-amd64'))
        git('update-index', '--skip-worktree', '--', 'DEPS')
        retained = self.job / 'retained-DEPS'
        retained_bytes = deps.read_bytes()
        os.link(deps, retained)
        rejected = fetch()
        self.assertNotEqual(rejected.returncode, 0)
        self.assertIn(b'shared Chromium DEPS', rejected.stderr)
        self.assertEqual(retained.read_bytes(), retained_bytes)
        retained.unlink()
        runner = self.job / 'relative-runner'
        runner.write_text('#!/bin/sh\nexec "$@"\n')
        runner.chmod(0o755)
        migrated = fetch(AEGIS_ANDROID_GCLIENT_RUNNER=os.path.relpath(runner))
        self.assertEqual(migrated.returncode, 0, migrated.stderr)
        self.assertEqual(git('rev-parse', 'HEAD'), android_commit)
        self.assertEqual(git('ls-files', '-v', '--', 'DEPS'), 'H DEPS')
        self.assertEqual(deps.read_bytes(), clean)

        config = site / '.gclient-other'
        for names in (['sibling'], ['src', 'src']):
            config.write_text('solutions = ' + repr([{'name': name} for name in names]))
            rejected = fetch()
            self.assertNotEqual(rejected.returncode, 0)
            self.assertIn(b'exactly one src solution', rejected.stderr)
            self.assertEqual(git('rev-parse', 'HEAD'), android_commit)
        android = {'name': 'src', 'url': env['CHROMIUM_SRC_URL'], 'custom_vars': {'checkout_android': True}}
        desktop = {'name': 'src', 'url': env['CHROMIUM_SRC_URL']}
        for alias in ('./src', 'src/', 'src//.'):
            config.write_text('solutions = ' + repr([android, {**desktop, 'name': alias}]))
            rejected = fetch()
            self.assertNotEqual(rejected.returncode, 0)
            self.assertIn(b'Duplicate gclient solution destination', rejected.stderr)
            self.assertEqual(git('rev-parse', 'HEAD'), android_commit)

        config.write_text('solutions = ' + repr([android]))
        component = repo / 'third_party/arcore-android-sdk'
        component.parent.mkdir(exist_ok=True)
        component.symlink_to(self.job, target_is_directory=True)
        graph = self.job / 'incoming-graph.json'
        graph.write_text(json.dumps({'src': {}, 'src/third_party/arcore-android-sdk/src': {}}))
        entered = self.job / 'mutating-sync'
        rejected = fetch(TEST_DEP_GRAPH=str(graph), TEST_SYNC_ENTERED=str(entered), GCLIENT_MAX_ATTEMPTS='1')
        self.assertNotEqual(rejected.returncode, 0)
        self.assertIn(b'physical directory', rejected.stderr)
        self.assertFalse(entered.exists())
        component.unlink()

        rejected = fetch(TEST_VPYTHON_ARCH='arm64', TEST_SYNC_ENTERED=str(entered), GCLIENT_MAX_ATTEMPTS='1')
        self.assertNotEqual(rejected.returncode, 0)
        self.assertIn(b'matching gclient, CIPD and vpython3', rejected.stderr)
        self.assertFalse(entered.exists())

        sibling = site / 'desktop-sibling'
        sibling.mkdir()
        (sibling / 'DEPS').write_text("target_os = ['android']")
        config.write_text('solutions = ' + repr([desktop, {'name': sibling.name}]))
        rejected = fetch(TEST_GCLIENT_ARCH='arm64', TEST_SYNC_CIPD_PLATFORM='linux-arm64', TEST_SYNC_ENTERED=str(entered))
        self.assertNotEqual(rejected.returncode, 0)
        self.assertIn(b'x64 gclient', rejected.stderr)
        self.assertFalse(entered.exists())
        (site / 'linked-solution').symlink_to(self.job, target_is_directory=True)
        for name in ('../another-site/solution', str(self.job), 'linked-solution/child'):
            with self.subTest(solution=name):
                config.write_text('solutions = ' + repr([android, {'name': name}]))
                rejected = fetch()
                self.assertNotEqual(rejected.returncode, 0)
                self.assertIn(b'registered Chromium site', rejected.stderr)
                self.assertEqual(git('rev-parse', 'HEAD'), android_commit)
        config.write_text('solutions = ' + repr([{**android, 'custom_deps': {'../outside-dependency': env['CHROMIUM_SRC_URL']}}]))
        rejected = fetch()
        self.assertNotEqual(rejected.returncode, 0)
        self.assertIn(b'registered Chromium site', rejected.stderr)
        for solutions in ([{**desktop, 'deps_file': 'ANDROID_DEPS'}],
                          [desktop, {'name': 'sibling', 'deps_file': 'ANDROID_DEPS'}]):
            with self.subTest(solutions=solutions):
                config.write_text(f"solutions = {solutions!r}\n")
                rejected = fetch(TEST_GCLIENT_ARCH='arm64', TEST_SYNC_CIPD_PLATFORM='linux-arm64')
                self.assertNotEqual(rejected.returncode, 0)
                self.assertIn(b'canonical DEPS', rejected.stderr)
                self.assertEqual(git('rev-parse', 'HEAD'), android_commit)
        for name, value in [('host_cpu', 'arm64'), ('host_os', 'mac'), ('checkout_x64', False),
                            ('checkout_linux', 'False'), ('non_git_source', False)]:
            with self.subTest(host_override=name):
                overrides = {**android['custom_vars'], name: value}
                config.write_text('solutions = ' + repr([{**android, 'custom_vars': overrides}]))
                rejected = fetch()
                self.assertNotEqual(rejected.returncode, 0)
                self.assertIn(name.encode(), rejected.stderr)
                self.assertEqual(git('rev-parse', 'HEAD'), android_commit)
        config.write_text("target_cpu = ['arm64']\ntarget_cpu_only = True\nsolutions = " + repr([android]))
        rejected = fetch()
        self.assertNotEqual(rejected.returncode, 0)
        self.assertIn(b'checkout_x64', rejected.stderr)
        for field, value in (('target_os', 'android'), ('target_cpu', 'x64'), ('target_cpu', ['x64', 1])):
            with self.subTest(field=field, value=value):
                config.write_text(f"{field} = {value!r}\nsolutions = {[android]!r}\n")
                rejected = fetch()
                self.assertNotEqual(rejected.returncode, 0)
                self.assertIn(f'array of strings for gclient {field}'.encode(), rejected.stderr)
                self.assertEqual(git('rev-parse', 'HEAD'), android_commit)
        config.write_text("solutions = " + repr([{**android, 'custom_vars': {'checkout_android': True,
                          'host_cpu': 'x64', 'host_os': 'linux', 'checkout_linux': 'True', 'checkout_x64': True}}]))
        allowed = fetch()
        self.assertEqual(allowed.returncode, 0, allowed.stderr)
        desktop_src = {**android, 'custom_vars': {'checkout_android': False}}
        # The sync guard rejects any android target_os on ARM64. Preflight must
        # reach the same verdict before HEAD, DEPS or the index change.
        config.write_text(f"target_os = ['android']\nsolutions = {[desktop_src]!r}\n")
        denied = fetch(TEST_GCLIENT_ARCH='arm64', TEST_SYNC_CIPD_PLATFORM='linux-arm64')
        self.assertNotEqual(denied.returncode, 0)
        self.assertIn(b'Android sync requires Linux x64 gclient and CIPD', denied.stderr)
        self.assertEqual(git('rev-parse', 'HEAD'), android_commit)
        self.assertEqual(git('status', '--porcelain', '--untracked-files=no'), '')
        config.write_text(f"target_os = ['android']\nsolutions = {[desktop_src, {'name': 'sibling'}]!r}\n")
        denied = fetch(TEST_GCLIENT_ARCH='arm64', TEST_SYNC_CIPD_PLATFORM='linux-arm64')
        self.assertNotEqual(denied.returncode, 0)
        self.assertIn(b'Android sync requires Linux x64 gclient and CIPD', denied.stderr)
        self.assertEqual(git('rev-parse', 'HEAD'), android_commit)
        selected = fetch()
        self.assertEqual(selected.returncode, 0, selected.stderr)
        self.assertEqual(git('rev-parse', 'HEAD'), desktop_commit)

        # The Mac launcher can sync a desktop sibling. Its own parsed DEPS
        # may select Android even when the top-level configuration did not.
        config.write_text('solutions = ' + repr([desktop, {'name': sibling.name}]))
        mac = {'TEST_SYNC_OS': 'Darwin', 'TEST_GCLIENT_SELECTED': '1',
               'TEST_SYNC_ENTERED': str(entered), 'GCLIENT_MAX_ATTEMPTS': '1'}
        rejected = fetch(**mac, TEST_PARSED_TARGET_OS='["mac", "android"]')
        self.assertNotEqual(rejected.returncode, 0)
        self.assertIn(b'Android sync requires Linux x64', rejected.stderr)
        self.assertFalse(entered.exists())
        accepted = fetch(**mac, TEST_PARSED_TARGET_OS='["mac"]')
        self.assertEqual(accepted.returncode, 0, accepted.stderr)
        self.assertTrue(entered.exists())
        entered.unlink()

        # A warm, pinned checkout needs no network. Exercise gclient's URL and
        # revision forms without contacting these fixture hosts.
        for url, protocol, remote in (
            ('http://example.invalid/src.git@refs/heads/main', 'https', 'https://example.invalid/src.git'),
            ('ssh://build-user@example.invalid/~/src.git@stable', None, 'ssh://build-user@example.invalid/~/src.git'),
            ('git@example.invalid:src.git', None, 'git@example.invalid:src.git'),
            ('git@example.invalid:src.git@stable', None, 'git@example.invalid:src.git'),
        ):
            with self.subTest(solution=url):
                src = {'name': 'src', 'url': url, 'managed': False, 'protocol_override': protocol}
                config.write_text(f'solutions = {[src]!r}\n')
                result = fetch(CHROMIUM_SRC_URL=remote, TEST_EXPECTED_PIN=desktop_commit)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(git('remote', 'get-url', 'origin'), remote)

        declared = 'http://declared.invalid/src'
        effective = 'http://effective.invalid/src'
        src = {'name': 'src', 'url': declared, 'protocol_override': 'https'}
        previous = git('remote', 'get-url', 'origin')
        for override in (None, effective):
            with self.subTest(override=override):
                src['custom_deps'] = {'src': override}
                config.write_text(f'solutions = {[src]!r}\n')
                result = fetch(CHROMIUM_SRC_URL='https://declared.invalid/src')
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(b'src', result.stderr)
                self.assertEqual(git('remote', 'get-url', 'origin'), previous)
        result = fetch(CHROMIUM_SRC_URL=effective, TEST_EXPECTED_PIN=desktop_commit)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(git('remote', 'get-url', 'origin'), effective)

    def migration_fixture(self):
        scripts = Path(cipd.__file__).resolve().parents[1]
        uname = self.job / 'uname'
        uname.write_text('#!/bin/sh\ncase "$1" in -s) echo Linux;; -m) echo aarch64;; esac\n')
        uname.chmod(0o755)
        env = {**os.environ, 'CHROMIUM_ROOT': str(self.site),
               'PATH': str(self.job) + os.pathsep + os.environ['PATH']}

        def enable(*args, check=True, conditional=False):
            argv = ['bash']
            if conditional:
                argv.extend(['-c', 'if source "$@"; then exit 0; else exit 1; fi', 'fixture'])
            return subprocess.run([*argv, str(scripts / 'enable-android-gclient.sh'), *args], env=env,
                                  check=check, capture_output=True, timeout=30)

        return self.site / '.gclient', enable

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Linux POSIX access ACLs')
    def test_gclient_replacement_preserves_named_and_absent_access_acl(self):
        import errno
        import struct

        config, enable = self.migration_fixture()
        # Linux posix_acl_xattr_header and entries for owner, named user,
        # owning group, mask and other. No external ACL command is required.
        acl = struct.pack('<I', 2) + b''.join(
            struct.pack('<HHI', tag, perm, uid) for tag, perm, uid in
            [(1, 6, 0xffffffff), (2, 4, 65534), (4, 0, 0xffffffff), (16, 4, 0xffffffff), (32, 0, 0xffffffff)])
        access = 'system.posix_acl_access'
        for named in (True, False):
            with self.subTest(named=named):
                config.write_text("solutions = [{'name': 'src'}]\n")
                if named:
                    try:
                        os.setxattr(config, access, acl)
                    except OSError as error:
                        if error.errno == errno.ENOTSUP:
                            self.skipTest('temporary filesystem does not support POSIX ACLs')
                        raise
                else:
                    os.removexattr(config, access)
                    os.setxattr(self.site, 'system.posix_acl_default', acl)
                mode = stat.S_IMODE(config.stat().st_mode)
                enable()
                self.assertEqual(stat.S_IMODE(config.stat().st_mode), mode)
                if named:
                    self.assertEqual(os.getxattr(config, access), acl)
                else:
                    self.assertNotIn(access, os.listxattr(config))

    @unittest.skipUnless(os.name == 'posix', 'producer subprocess lock inheritance')
    def test_producer_passes_exclusive_site_lock_to_shell(self):
        script = Path(cipd.__file__).resolve().parents[1] / 'common.sh'
        with cipd.chromium_site_lock(self.site, exclusive=True) as fd:
            args = ['bash', '-c', 'source "$1" && lock_chromium_cipd_site', 'fixture', str(script)]
            env = {**os.environ, 'CHROMIUM_ROOT': str(self.site), 'AEGIS_CHROMIUM_SITE_LOCK_FD': str(fd)}
            denied = subprocess.run(args, env=env, capture_output=True, timeout=10)
            self.assertNotEqual(denied.returncode, 0)
            subprocess.run(args, env=env, pass_fds=(fd,), check=True, capture_output=True, timeout=10)
            with self.assertRaises(BlockingIOError), cipd.read_site(self.site):
                self.fail('nested shell released the producer lock')

    @unittest.skipUnless(os.name == 'posix', 'Linux setup shell fixture')
    def test_migration_stays_in_locked_site_if_checkout_rotates_after_read(self):
        # All three directories belong to this test. Rotate after parsing the old
        # bytes and before publishing, without relying on process timing.
        self.site = self.job / 'current-site'
        self.site.mkdir()
        config, enable = self.migration_fixture()
        original = "solutions = [{'name': 'src'}]\n"
        config.write_text(original)
        replacement = self.job / 'next-site'
        replacement.mkdir()
        replacement_config = original + '# separate site\n'
        (replacement / '.gclient').write_text(replacement_config)
        hook = self.job / 'python3'
        hook.write_text(f'#!{sys.executable}\n' + """import ast, os, sys
from pathlib import Path
site = Path(os.environ['CHROMIUM_ROOT'])
if sys.argv[1:3] != ['-ISB', '-'] or len(sys.argv) != 7:
    os.execv(sys.executable, [sys.executable, *sys.argv[1:]])
parse = ast.parse
def rotate_after_parse(*args, **kwargs):
    tree = parse(*args, **kwargs)
    ast.parse = parse
    site.rename(site.with_name('old-site'))
    site.with_name('next-site').rename(site)
    return tree
ast.parse = rotate_after_parse
sys.argv = sys.argv[2:]
exec(compile(sys.stdin.read(), '<migration>', 'exec'))
""")
        hook.chmod(0o755)
        result = enable(check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b'changed during migration', result.stderr)
        self.assertEqual(config.read_text(), replacement_config)
        self.assertEqual((self.job / 'old-site/.gclient').read_text(), original)
        self.assertEqual(list(self.site.glob('.gclient.aegis-*')), [])
        self.assertEqual(list((self.job / 'old-site').glob('.gclient.aegis-*')), [])

    @unittest.skipUnless(os.name == 'posix', 'Linux setup shell fixture')
    def test_enable_android_restores_pinned_tools_in_src_solution(self):
        config, enable = self.migration_fixture()
        mold = 'src/buildtools/third_party/mold/cipd'
        package = mold + ':chromium/buildtools/third_party/mold/mold'
        gperf = 'src/third_party/gperf/cipd'
        other = {'name': 'other', 'custom_deps': {package: None}}
        for previous in ({}, {package: None, gperf: None}, {mold: None, package: None}):
            with self.subTest(previous=previous):
                original = {'src/my-dep': 'https://example.invalid/override', **previous}
                solutions = [other, {'name': 'src', 'custom_deps': original}]
                fixture = repr(solutions).replace(f'{gperf!r}: None',
                                                 f'({gperf!r}): (  # comma, and ) in a comment\n None)')
                config.write_text(f'solutions = {fixture}\ntarget_os = ["linux"]\n'
                                  'raise RuntimeError("must not evaluate site configuration")\n')
                before = config.read_bytes()
                with cipd.read_site(self.site), self.assertRaises(subprocess.CalledProcessError) as failure:
                    enable()
                self.assertIn(b'Another Chromium sync or CIPD verification', failure.exception.stderr)
                self.assertEqual(config.read_bytes(), before)
                enable()
                first = config.read_bytes()
                parsed = ast.parse(first)
                others, src = ast.literal_eval(parsed.body[0].value)
                self.assertEqual(other, others)
                deps = src['custom_deps']
                self.assertFalse(set(deps) & {mold, package, gperf})
                self.assertEqual(deps['src/my-dep'], original['src/my-dep'])
                self.assertIn('src/third_party/wayland-protocols/gtk', deps)
                self.assertEqual(ast.literal_eval(parsed.body[1].value), ['android', 'linux'])
                self.assertFalse((self.site / gperf / 'bin/gperf').is_symlink())
                enable()
                self.assertEqual(config.read_bytes(), first)

    @unittest.skipUnless(os.name == 'posix', 'Linux setup shell fixture')
    def test_plain_enable_bootstraps_an_android_compatible_lock(self):
        config, enable = self.migration_fixture()
        config.write_text("solutions = [{'name': 'src'}]\n")
        self.source.chmod(0o755)
        lock = self.site / '.aegis-cipd.lock'
        lock.unlink()
        enable()
        targets = ast.parse(config.read_bytes()).body[-1]
        self.assertEqual(targets.targets[0].id, 'target_os')
        self.assertEqual(ast.literal_eval(targets.value), ['android'])
        mode = stat.S_IMODE(lock.stat().st_mode)
        self.assertFalse(mode & 0o022, f'New legacy lock has mode {mode:04o}')
        identity = cipd.android_site_identity(self.site)
        with cipd.chromium_site_lock(self.site, exclusive=True, inspect_git=False) as fd:
            self.assertFalse(cipd.android_build_uses_private_inputs(self.site, self.source, descriptor=fd,
                                                                   expected_identity=identity))

    @unittest.skipUnless(os.name == 'posix', 'Linux setup shell fixture')
    def test_migration_checks_src_android_override_before_writing(self):
        config, enable = self.migration_fixture()
        other = {'name': 'other', 'custom_vars': {'checkout_android': False}}
        for selection in (False, 'False', True, 'True'):
            with self.subTest(selection=selection):
                src = {'name': 'src', 'custom_vars': {'checkout_android': selection}}
                original = 'solutions = ' + repr([other, src]) + "\ntarget_os = ['linux']\n"
                config.write_text(original)
                result = enable(check=False)
                if selection is False or selection == 'False':
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(b'src custom_vars.checkout_android', result.stderr)
                    self.assertEqual(config.read_text(), original)
                else:
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn('"android"', config.read_text())

    @unittest.skipUnless(os.name == 'posix', 'Linux setup shell fixture')
    def test_migration_preserves_evaluated_dependency_keys_and_target_tuples(self):
        config, enable = self.migration_fixture()
        prefix = "'src/third_party/' + 'wayland-protocols/gtk'"
        template = "solutions = [{'name': 'src', 'custom_deps': {%s: 'my-override', 'src/%%s' %% 'local-dep': 'keep'}}]\n"
        for original, expected in [("('android',)", ('android',)), ("'linux',", ('android', 'linux')),
                                   ("('linux', 'unix')", ('android', 'linux', 'unix'))]:
            with self.subTest(original=original):
                config.write_text(template % prefix + 'target_os = ' + original + '\n')
                enable()
                first = config.read_text()
                self.assertEqual(first.count(prefix), 1)
                self.assertIn("'src/%s' % 'local-dep': 'keep'", first)
                self.assertNotIn('"src/third_party/wayland-protocols/gtk": None', first)
                self.assertIn(prefix + ": 'my-override'", first)
                self.assertEqual(ast.literal_eval(ast.parse(first).body[1].value), expected)
                enable()
                self.assertEqual(config.read_text(), first)
        unknown = template % "some_key"
        config.write_text(unknown)
        self.assertNotEqual(enable(check=False).returncode, 0)
        self.assertEqual(config.read_text(), unknown)

    @unittest.skipUnless(os.name == 'posix', 'Linux setup shell fixture')
    def test_android_setup_refuses_alternate_gclient_before_editing_or_locking(self):
        with patch.dict(os.environ, {'GCLIENT_FILE': '.gclient-other'}):
            config, enable = self.migration_fixture()
            config.write_text("solutions = [{'name': 'src'}]\n")
            alternate = self.site / '.gclient-other'
            alternate.write_text("target_os = ['linux']\n")
            before = (config.read_bytes(), alternate.read_bytes())
            lock = self.site / '.aegis-cipd.lock'
            lock.unlink()
            for args in ((), ('--verified-sync',)):
                result = enable(*args, check=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(b'GCLIENT_FILE=.gclient', result.stderr)
                self.assertEqual((config.read_bytes(), alternate.read_bytes()), before)
                self.assertFalse(lock.exists())

    @unittest.skipUnless(os.name == 'posix', 'Linux setup shell fixture')
    def test_verified_sync_validates_the_whole_configuration_before_editing(self):
        config, enable = self.migration_fixture()
        solution = {'name': 'src', 'url': 'https://chromium.googlesource.com/chromium/src.git',
                    'managed': True, 'custom_deps': {}, 'custom_vars': {}}
        for overrides, extra in [({}, 'raise RuntimeError("unsupported statement")'),
                                 ({}, 'target_os = list(("android",))'),
                                 ({}, 'solutions = []'),
                                 ({}, 'target_os = ["android", "win"]'),
                                 ({}, 'target_os = ["android"]\ntarget_os_only = True'),
                                 ({}, 'target_cpu = ["arm64", "riscv64"]'),
                                 ({}, 'target_cpu = ["arm64"]\ntarget_cpu_only = True'),
                                 ({'url': 'https://example.invalid/src'}, ''),
                                 ({'custom_hooks': ['entry']}, ''),
                                 ({'custom_vars': {'checkout_android': False}}, ''),
                                 ({'custom_deps': {'src/v8': 'another-source'}}, ''),
                                 ({'custom_deps': {'src/third_party/skia': None}}, '')]:
            with self.subTest(overrides=overrides, extra=extra):
                data = f'solutions = {[{**solution, **overrides}]!r}\n{extra}\n'
                config.write_text(data)
                self.assertNotEqual(enable('--verified-sync', check=False).returncode, 0)
                self.assertEqual(config.read_text(), data)
        config.write_text(f'solutions = {[solution]!r}\nraise RuntimeError("invalid configuration")\n')
        before = config.read_bytes()
        self.assertNotEqual(enable('--verified-sync', conditional=True, check=False).returncode, 0)
        self.assertEqual(config.read_bytes(), before)
        config.write_text(f'solutions = {[solution]!r}\n')
        before = config.read_bytes()
        with cipd.read_site(self.site):
            self.assertNotEqual(enable('--verified-sync', conditional=True, check=False).returncode, 0)
        self.assertEqual(config.read_bytes(), before)
        solution['managed'] = False
        orderfile = 'src/android_webview/tools/orderfiles/arm64:chromium/android_webview/tools/orderfiles/'
        solution['custom_deps'] = {'src/third_party/gperf/cipd': None, orderfile + 'arm64': None}
        config.write_text(f'solutions = {[solution]!r}\ntarget_os = ["linux", "android"]\n'
                          'target_os_only = True\ntarget_cpu = ["x64", "arm64"]\ntarget_cpu_only = True\n')
        config.chmod(0o660)
        before = config.read_bytes()
        self.assertIn(b'exclusive write access', enable('--verified-sync', check=False).stderr)
        self.assertEqual(config.read_bytes(), before)
        config.chmod(0o644)
        enable('--verified-sync')
        first = config.read_bytes()
        migrated = ast.literal_eval(ast.parse(first).body[0].value)[0]['custom_deps']
        self.assertNotIn(orderfile + 'arm64', migrated)
        self.assertIn(orderfile + 'arm64_webview_pgo', migrated)
        enable('--verified-sync')
        self.assertEqual(config.read_bytes(), first)

    @unittest.skipUnless(os.name == 'posix', 'POSIX site access')
    def test_verified_sync_rejects_a_writable_site_ancestor_before_locking(self):
        ancestor = self.site / 'unsafe-parent'
        ancestor.mkdir(mode=0o700)
        ancestor.chmod(0o770)
        self.site = ancestor / 'site'
        self.site.mkdir(mode=0o700)
        config, enable = self.migration_fixture()
        original = "solutions = [{'name': 'src', 'url': 'https://chromium.googlesource.com/chromium/src.git'}]\n"
        config.write_text(original)
        config.chmod(0o600)
        self.assertIn(b'Untrusted tool snapshot directory', enable('--verified-sync', check=False).stderr)
        self.assertFalse((self.site / '.aegis-cipd.lock').exists())
        self.assertEqual(config.read_text(), original)
        ancestor.chmod(0o750)
        enable('--verified-sync')
        self.assertTrue((self.site / '.aegis-cipd.lock').is_file())

    @unittest.skipUnless(os.name == 'posix', 'POSIX config link identity')
    def test_verified_sync_rejects_a_shared_gclient_before_editing(self):
        config, enable = self.migration_fixture()
        original = "solutions = [{'name': 'src', 'url': 'https://chromium.googlesource.com/chromium/src.git'}]\n"
        config.write_text(original)
        config.chmod(0o600)
        shared = self.site / 'shared-gclient'
        os.link(config, shared)
        info = config.stat()
        result = enable('--verified-sync', check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b'single-link .gclient', result.stderr)
        self.assertEqual(config.read_text(), original)
        self.assertEqual((config.stat().st_ino, config.stat().st_ctime_ns), (info.st_ino, info.st_ctime_ns))
        self.assertEqual(shared.read_text(), original)
        self.assertEqual(list(self.site.glob('.gclient.aegis-*')), [])

    @unittest.skipUnless(os.name == 'posix', 'POSIX physical site paths')
    def test_verified_sync_normalizes_a_physical_site_path(self):
        config, _ = self.migration_fixture()
        config.write_text("solutions = [{'name': 'src', 'url': 'https://chromium.googlesource.com/chromium/src.git'}]\n")
        config.chmod(0o600)
        scripts = Path(cipd.__file__).resolve().parents[1]
        env = {**os.environ, 'CHROMIUM_ROOT': str(self.site) + '/./',
               'PATH': str(self.job) + os.pathsep + os.environ['PATH']}
        result = subprocess.run(['bash', str(scripts / 'enable-android-gclient.sh'), '--verified-sync'],
                                env=env, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(b'target_os = ["android"]', config.read_bytes())

    @unittest.skipUnless(os.name == 'posix', 'POSIX legacy root ownership')
    def test_verified_sync_rejects_a_legacy_sticky_root_before_locking(self):
        config, enable = self.migration_fixture()
        original = "solutions = [{'name': 'src', 'url': 'https://chromium.googlesource.com/chromium/src.git'}]\n"
        config.write_text(original)
        config.chmod(0o600)
        lock = self.site / '.aegis-cipd.lock'
        lock.unlink()
        self.site.chmod(0o1777)
        result = enable('--verified-sync', check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b'exclusive write access', result.stderr)
        self.assertFalse(lock.exists())
        self.assertEqual(config.read_text(), original)

    @unittest.skipUnless(os.name == 'posix', 'POSIX site access')
    def test_verified_sync_rejects_a_site_reached_through_an_alias(self):
        physical = self.site
        (physical / '.gclient').write_text("solutions = [{'name': 'src'}]\n")
        alias = self.job / 'site-alias'
        alias.symlink_to(physical, target_is_directory=True)
        self.site = alias
        _, enable = self.migration_fixture()
        result = enable('--verified-sync', check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b'without symlinks', result.stderr)


    @unittest.skipUnless(os.name == 'posix', 'POSIX site access')
    def test_verified_sync_preserves_the_chromium_github_mirror(self):
        config, enable = self.migration_fixture()
        config.write_text("solutions = [{'name': 'src', 'url': 'https://github.com/chromium/chromium.git', "
                          "'managed': False, 'custom_deps': {}, 'custom_vars': {}}]\n"
                          "target_os = ['android']\n")
        config.chmod(0o600)
        enable('--verified-sync')
        solution = ast.literal_eval(ast.parse(config.read_bytes()).body[0].value)[0]
        self.assertEqual(solution['url'], 'https://github.com/chromium/chromium.git')
        self.assertIs(solution['managed'], False)

    def test_stale_product_pin_fails_offline_before_profile_selection(self):
        with patch.object(cipd, 'PINS', self.pins):
            self.assertEqual(cipd.read_package_pins(self.commit_id)['chromiumCommit'], self.commit_id)
            with self.assertRaisesRegex(ValueError, 'No Android CIPD pins'):
                cipd.read_package_pins('0' * 40)

    def test_offline_pin_loader_checks_blob_and_immutable_instance(self):
        original = self.pins.read_bytes()
        wrong_algorithm = base64.urlsafe_b64encode(bytes(33)).decode()
        fields = [('depsBlob', None), ('depsBlob', 'not-a-git-blob'), ('instance_id', None),
                  ('instance_id', 'latest'), ('instance_id', wrong_algorithm)]
        for field, invalid in fields:
            with self.subTest(field=field, invalid=invalid), patch.object(cipd, 'PINS', self.pins):
                pins = json.loads(original)
                entry = pins if field == 'depsBlob' else pins['packages'][self.subdir][0]
                if invalid is None:
                    del entry[field]
                else:
                    entry[field] = invalid
                self.pins.write_text(json.dumps(pins))
                with self.assertRaisesRegex(ValueError, 'DEPS blob|instance ID'):
                    cipd.read_package_pins(self.commit_id)

    def test_linux_x64_selectors_use_vars_and_match_each_package_in_its_directory(self):
        contents = """vars = {'revision': Str('2@1'), 'prefix': 'infra/tools/'}
deps = {'src/tool': {'dep_type': 'cipd', 'packages': [
    {'package': Var('prefix') + 'bin/${{platform}}', 'version': 'version:' + Var('revision')}]}}"""
        row = {'package': 'infra/tools/bin/linux-amd64', 'version': 'version:2@1'}
        cipd.check_deps_selectors(contents, {'src/tool': [row]})
        for path, overrides in [('src/moved', {}), ('src/tool', {'package': 'infra/tools/other'}),
                                ('src/tool', {'version': 'version:1@9'})]:
            with self.subTest(path=path, overrides=overrides), self.assertRaisesRegex(ValueError, 'Chromium DEPS'):
                cipd.check_deps_selectors(contents, {path: [{**row, **overrides}]})

    def test_source_roll_cannot_accept_a_previous_installed_package(self):
        # The runner and pin file still agree on an old immutable instance.
        new_instance = base64.urlsafe_b64encode(b'Z' * 32 + bytes([2])).decode()
        self.deps.write_text(self.deps.read_text().replace(self.pin['instance_id'], new_instance))
        self.git('add', 'DEPS')
        self.commit()
        self.commit_id = self.git('rev-parse', 'HEAD')
        pins = json.loads(self.pins.read_text())
        pins.update(chromiumCommit=self.commit_id, depsBlob=self.git('rev-parse', 'HEAD:DEPS'))
        self.pins.write_text(json.dumps(pins))
        with self.assertRaisesRegex(ValueError, 'selectors differ from Chromium DEPS'):
            self.verify()
        self.assertEqual(list(self.job.iterdir()), [])

    def test_offline_tag_requires_the_resolver_record_for_that_selector(self):
        tag = 'version:1.0'
        row = dict(self.pin, version=tag)
        required = {self.subdir: [row]}
        lock = self.site / 'resolved-versions.txt'
        lock.write_text(f"{row['package']}\n\t{tag}\n\t{row['instance_id']}\n")
        pins = {'resolvedVersionsSha256': hashlib.sha256(lock.read_bytes()).hexdigest()}
        cipd.check_offline_resolutions(lock, pins, required)
        row['version'] = 'version:2.0'
        with self.assertRaisesRegex(ValueError, 'tag resolution'):
            cipd.check_offline_resolutions(lock, pins, required)
        lock.write_text(lock.read_text().replace(tag, row['version']))
        with self.assertRaisesRegex(ValueError, 'pinned digest'):
            cipd.check_offline_resolutions(lock, pins, required)

    def test_shared_tag_must_match_in_every_installation_directory(self):
        row = dict(self.pin, version='version:1')
        lock = self.site / 'resolved-versions.txt'
        lock.write_text(f"{row['package']}\n{row['version']}\n{row['instance_id']}\n")
        pins = {'resolvedVersionsSha256': hashlib.sha256(lock.read_bytes()).hexdigest()}
        required = {'src/first': [row.copy()], 'src/second': [row.copy()]}
        for complete in (False, True):
            cipd.check_offline_resolutions(lock, pins, required, complete=complete)
        for directory in required:
            with self.subTest(directory=directory):
                required[directory][0]['instance_id'] = base64.urlsafe_b64encode(b'Z' * 32 + bytes([2])).decode()
                for complete in (False, True):
                    with self.assertRaisesRegex(ValueError, 'tag resolution'):
                        cipd.check_offline_resolutions(lock, pins, required, complete=complete)
                required[directory][0]['instance_id'] = row['instance_id']

    def test_complete_resolutions_reject_a_tag_replaced_by_its_instance(self):
        lock = self.site / 'resolved-versions.txt'
        lock.write_text(f"{self.pin['package']}\n\tversion:1\n\t{self.pin['instance_id']}\n")
        pins = {'resolvedVersionsSha256': hashlib.sha256(lock.read_bytes()).hexdigest()}
        required = {self.subdir: [dict(self.pin, version=self.pin['instance_id'])]}
        cipd.check_offline_resolutions(lock, pins, required)
        with self.assertRaisesRegex(ValueError, 'selectors differ'):
            cipd.check_offline_resolutions(lock, pins, required, complete=True)

    def test_offline_resolution_requires_a_bounded_regular_file(self):
        record = self.site / 'resolved-versions.txt'
        tagged = {self.subdir: [dict(self.pin, version='version:1')]}
        with record.open('wb') as stream:
            stream.truncate(1024 * 1024 + 1)
        with self.assertRaisesRegex(ValueError, 'too large'):
            cipd.check_offline_resolutions(record, {}, tagged)
        record.unlink()
        record.mkdir()
        with self.assertRaisesRegex(ValueError, 'Invalid offline CIPD resolution file'):
            cipd.check_offline_resolutions(record, {}, tagged)

    @unittest.skipUnless(os.name == 'posix', 'Linux setup shell fixture')
    def test_migrate_concatenated_solution_and_target_declarations(self):
        config, enable = self.migration_fixture()
        extra = "[{'name': 'other', 'url': 'unused'}]"
        formatted = "'%s/%s' % ('src', 'third_party/' + 'gperf/cipd')"
        config.write_text('solutions = ' + extra + " + [{'name': 'src', 'custom_deps': {" + formatted + ": None}}]\n"
                          "target_os = ('linux',) + ('unix',)\n")
        enable()
        first = config.read_text()
        self.assertIn(extra, first)
        self.assertNotIn(formatted, first)
        self.assertIn("('android', 'linux') + ('unix',)", first)
        self.assertIn('src/third_party/wayland-protocols/gtk', first)
        enable()
        self.assertEqual(first, config.read_text())

    def test_immutable_version_must_match_the_resolved_pin(self):
        pins = json.loads(self.pins.read_text())
        row = pins['packages'][self.subdir][0]
        row['version'] = base64.urlsafe_b64encode(b'X' * 32 + bytes([2])).decode()
        self.pins.write_text(json.dumps(pins))
        with patch.object(cipd, 'PINS', self.pins):
            with self.assertRaisesRegex(ValueError, 'Immutable CIPD version'):
                cipd.read_package_pins(self.commit_id)
            row['version'] = 'version:1.0'
            for digest in (None, 'bad', 42):
                with self.subTest(digest=digest):
                    pins['resolvedVersionsSha256'] = digest
                    self.pins.write_text(json.dumps(pins))
                    with self.assertRaisesRegex(ValueError, 'resolution digest'):
                        cipd.read_package_pins(self.commit_id)
            pins['resolvedVersionsSha256'] = 'a' * 64
            self.pins.write_text(json.dumps(pins))
            self.assertEqual(cipd.read_package_pins(self.commit_id), pins)

    def test_installed_payload_read_uses_the_authenticated_length(self):
        original = self.payload.read_bytes()
        for changed in (original + b'new data', original[:-1]):
            with self.subTest(length=len(changed)), patch.object(
                    cipd, 'installed_regular_file', return_value=io.BytesIO(changed)):
                with self.assertRaisesRegex(ValueError, 'verified size'):
                    cipd.verify_archive(self.archive, self.directory, self.pin)

    def test_installed_stream_checks_descriptor_identity_before_reading(self):
        expected = self.payload.lstat()
        other = self.job / 'other.jar'
        other.write_bytes(self.payload.read_bytes())
        with patch.object(cipd.os, 'fstat', return_value=other.stat()):
            with self.assertRaisesRegex(ValueError, 'changed'):
                with cipd.installed_regular_file(self.payload, expected, 'changed'):
                    self.fail('mismatched descriptor must not be read')

    def test_job_scoped_git_trust_only_forwards_the_exact_checkout(self):
        config = self.job / 'job.gitconfig'
        self.git('config', '--file', str(config), 'safe.directory', self.source.as_posix())
        env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
        reset = ['-c', 'safe.directory=']
        exact = [*reset, '-c', f'safe.directory={self.source.as_posix()}']
        with patch.dict(os.environ, {**env, 'GIT_CONFIG_GLOBAL': str(config)}, clear=True):
            self.assertEqual(cipd.scoped_git_trust(self.source, 'git', env), exact)
            with patch.dict(os.environ, {'GIT_CONFIG_COUNT': '1', 'GIT_CONFIG_KEY_0': 'safe.directory',
                                         'GIT_CONFIG_VALUE_0': ''}):
                self.assertEqual(cipd.scoped_git_trust(self.source, 'git', env), reset)
            config.write_text('[safe]\n\tdirectory = *\n')
            # An empty job entry clears the inherited wildcard for the Git
            # process that performs the actual repository identity checks.
            with patch.dict(os.environ, {'GIT_CONFIG_COUNT': '1', 'GIT_CONFIG_KEY_0': 'safe.directory',
                                         'GIT_CONFIG_VALUE_0': ''}):
                self.assertEqual(cipd.scoped_git_trust(self.source, 'git', env), reset)
            self.assertEqual(cipd.scoped_git_trust(self.source, 'git', env), reset)
            with patch.dict(os.environ, {'GIT_CONFIG_COUNT': '2', 'GIT_CONFIG_KEY_0': 'core.worktree',
                                         'GIT_CONFIG_VALUE_0': str(self.job), 'GIT_CONFIG_KEY_1': 'safe.directory',
                                         'GIT_CONFIG_VALUE_1': str(self.source)}):
                self.assertEqual(cipd.scoped_git_trust(self.source, 'git', env), exact)
                self.assertEqual(self.verify()['sourceHead'], self.commit_id)

    def test_exact_checkout_trust_uses_gits_path_expansion(self):
        config = self.job / 'path trust.gitconfig'
        self.git('config', '--file', str(config), 'safe.directory', '~/CI Checkout/src')
        expanded = Path(self.git('config', '--file', str(config), '--type=path', '--get', 'safe.directory'))
        self.assertTrue(expanded.is_absolute())
        env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
        with patch.dict(os.environ, {**env, 'GIT_CONFIG_GLOBAL': str(config)}, clear=True):
            self.assertEqual(cipd.scoped_git_trust(expanded, 'git', env),
                             ['-c', 'safe.directory=', '-c', f'safe.directory={expanded.as_posix()}'])
            self.assertEqual(cipd.scoped_git_trust(expanded.parent, 'git', env), ['-c', 'safe.directory='])

    def test_profiles_select_runtime_and_packaging_tools(self):
        pins = json.loads(cipd.PINS.read_text())
        for profile in ('apk', 'internal', 'aab'):
            packages = cipd.required_packages(pins, profile)
            self.assertIn('src/third_party/android_build_tools/aapt2/cipd', packages)
            self.assertIn('src/third_party/android_toolchain/ndk', packages)
            self.assertIn('src/third_party/kotlinc/current', packages)
            self.assertIn('src/third_party/arcore-android-sdk-client/cipd', packages)
            self.assertIn('src/third_party/gperf/cipd', packages)
            self.assertIn('src/third_party/typescript/linux-amd64/src', packages)
            self.assertIn('src/buildtools/third_party/mold/cipd', packages)
            self.assertTrue(cipd.DAWN_GO_DIRECTORIES <= packages.keys())
            for directory in ('src/third_party/hamcrest/cipd', 'src/third_party/aosp_dalvik/cipd'):
                self.assertEqual(directory in packages, profile == 'internal')
            self.assertEqual(cipd.BUNDLETOOLS in packages, profile == 'aab')


@unittest.skipUnless(os.name == 'posix', 'POSIX locks')
class SiteLockOpenTests(unittest.TestCase):
    def test_existing_lock_uses_writable_fd_for_nfs_exclusive_flock(self):
        import errno
        import fcntl

        with tempfile.TemporaryDirectory() as directory:
            site = Path(directory).resolve()
            lock = site / '.aegis-cipd.lock'
            lock.write_bytes(b'persistent lock inode')
            inode = lock.stat().st_ino
            real_open = os.open
            real_flock = fcntl.flock
            flags = []
            access = []
            read_only = False

            def opened(path, mode, *args, **kwargs):
                if Path(path) == lock:
                    flags.append(mode)
                    if read_only and mode & os.O_ACCMODE == os.O_RDWR:
                        raise PermissionError(errno.EACCES, 'read-only account')
                return real_open(path, mode, *args, **kwargs)

            def nfs_flock(descriptor, operation):
                mode = fcntl.fcntl(descriptor, fcntl.F_GETFL) & os.O_ACCMODE
                access.append(mode)
                if operation & fcntl.LOCK_EX and mode != os.O_RDWR:
                    raise OSError(errno.EBADF, 'NFS exclusive lock requires write access')
                return real_flock(descriptor, operation)

            with (patch.object(cipd.os, 'open', side_effect=opened),
                  patch.object(fcntl, 'flock', side_effect=nfs_flock)):
                with cipd.chromium_site_lock(site, exclusive=False, inspect_git=False):
                    pass
                with cipd.chromium_site_lock(site, exclusive=True, inspect_git=False):
                    pass
                read_only = True
                with self.assertRaises(OSError) as rejected:
                    with cipd.chromium_site_lock(site, exclusive=True, inspect_git=False):
                        self.fail('A failed NFS flock cannot supply a lease')
                self.assertEqual(rejected.exception.errno, errno.EBADF)
            with patch.object(cipd.os, 'open', side_effect=opened):
                with cipd.chromium_site_lock(site, exclusive=True, inspect_git=False) as descriptor:
                    self.assertEqual(fcntl.fcntl(descriptor, fcntl.F_GETFL) & os.O_ACCMODE, os.O_RDONLY)
            self.assertEqual(access, [os.O_RDONLY, os.O_RDWR, os.O_RDONLY])
            self.assertTrue(flags)
            self.assertTrue(all(not value & (os.O_CREAT | os.O_TRUNC) for value in flags))
            self.assertTrue(all(value & os.O_NOFOLLOW for value in flags))
            self.assertEqual(lock.stat().st_ino, inode)
            self.assertEqual(lock.read_bytes(), b'persistent lock inode')

    def test_legacy_creator_retries_an_exclusive_creation_race(self):
        with tempfile.TemporaryDirectory() as directory:
            site = Path(directory).resolve()
            lock = site / '.aegis-cipd.lock'
            real_open = os.open
            attempts = []

            def opened(path, flags, *args, **kwargs):
                if Path(path) == lock:
                    attempts.append(flags)
                    if flags & os.O_CREAT:
                        os.close(real_open(lock, os.O_CREAT | os.O_EXCL | os.O_RDONLY, 0o600))
                        raise FileExistsError('competing legacy creator won')
                return real_open(path, flags, *args, **kwargs)

            with patch.object(cipd.os, 'open', side_effect=opened):
                descriptor = cipd.open_site_lock(site, create=True)
            os.close(descriptor)
            self.assertEqual(len(attempts), 3)
            self.assertEqual(bool(attempts[1] & os.O_EXCL), True)
            self.assertFalse(attempts[-1] & os.O_CREAT)

    def test_registered_missing_or_redirected_lock_is_never_created(self):
        with tempfile.TemporaryDirectory() as directory:
            site = Path(directory).resolve()
            lock = site / '.aegis-cipd.lock'
            with patch.object(cipd, 'site_registration', return_value={'schemaVersion': 1}):
                with self.assertRaisesRegex(ValueError, 'provision'):
                    cipd.open_site_lock(site, create=True)
            self.assertFalse(os.path.lexists(lock))
            target = site / 'target'
            target.touch()
            lock.symlink_to(target)
            with self.assertRaises(OSError):
                cipd.open_site_lock(site, create=True)

    def test_replacement_after_open_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            site = Path(directory).resolve()
            lock = site / '.aegis-cipd.lock'
            lock.touch()
            original = cipd.check_site_lock

            def replaced(path, descriptor, **kwargs):
                lock.rename(site / 'old-lock')
                lock.touch()
                original(path, descriptor, **kwargs)

            with patch.object(cipd, 'check_site_lock', side_effect=replaced):
                with self.assertRaisesRegex(ValueError, 'lock changed'):
                    cipd.open_site_lock(site)

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Linux inherited flock observation')
    def test_inherited_mode_rejects_open_unlocked_fd_and_preserves_exclusion(self):
        import fcntl
        with tempfile.TemporaryDirectory() as directory:
            site = Path(directory).resolve()
            lock = site / '.aegis-cipd.lock'
            lock.touch()
            with lock.open('rb') as stream:
                with self.assertRaisesRegex(ValueError, 'no verifiable flock'):
                    cipd.site_lock_mode(site, stream.fileno())
                for mode, expected in ((fcntl.LOCK_SH, 'shared'), (fcntl.LOCK_EX, 'exclusive')):
                    fcntl.flock(stream, mode)
                    self.assertEqual(cipd.site_lock_mode(site, stream.fileno()), expected)
                    with lock.open('rb') as probe, self.assertRaises(BlockingIOError):
                        fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    self.assertEqual(cipd.site_lock_mode(site, stream.fileno()), expected)


if __name__ == '__main__':
    unittest.main()
