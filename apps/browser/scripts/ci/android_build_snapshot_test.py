"""Regressions for importing maintenance-owned inputs as private build data."""
from pathlib import Path
import os
import subprocess
import tempfile
import shutil
import sys
import unittest
from unittest.mock import patch, Mock

from android_build_snapshot import copy_source, snapshot_git, record_snapshot, retained_snapshot, verify_private_inputs


@unittest.skipUnless(os.name == 'posix', 'Android snapshots use POSIX account isolation')
class SnapshotTests(unittest.TestCase):
    def test_formal_build_requires_the_recursive_dependency_verifier(self):
        identities = dict.fromkeys(('chromiumBase', 'sourceHead', 'chromiumTree', 'v8Tree'), 'a' * 40)
        with (patch('android_build_snapshot.snapshot_git', return_value=b'a' * 40),
              patch('android_build_snapshot.trusted_program', side_effect=str),
              patch('android_build_snapshot.runpy.run_path', return_value={})):
            with self.assertRaisesRegex(ValueError, 'recursive dependency verifier'):
                verify_private_inputs(Path('/unused'), Path('/unused'), identities, 'apk')

    def test_formal_receipt_binds_private_dependencies_and_tools(self):
        identities = dict.fromkeys(('chromiumBase', 'sourceHead', 'chromiumTree', 'v8Tree'), 'a' * 40)
        validator = Mock(return_value='b' * 64)
        driver = {'git': Mock(return_value='c' * 40), 'android_dependency_digest': validator}
        with tempfile.TemporaryDirectory() as directory:
            job, site = Path(directory), Path('/registered')
            with (patch('android_build_snapshot.snapshot_git', return_value=b'a' * 40),
                  patch('android_build_snapshot.trusted_program', side_effect=str),
                  patch('android_build_snapshot.runpy.run_path', return_value=driver),
                  patch('android_build_snapshot.read_package_pins', return_value={}),
                  patch('android_build_snapshot.required_packages', return_value={}),
                  patch('android_build_snapshot.verify_installation',
                        return_value={'verifiedCipdSha256': 'd' * 64}) as installed,
                  patch.dict(os.environ, {'CUSTOM_CIPD_CLIENT': sys.executable})):
                receipt = verify_private_inputs(job, site, identities, 'apk')
            self.assertEqual(receipt['gitDependenciesSha256'], 'b' * 64)
            self.assertEqual(receipt['verifiedCipdSha256'], 'd' * 64)
            self.assertEqual(receipt['v8Tree'], identities['v8Tree'])
            self.assertEqual(validator.call_args.args[0], job / 'src')
            self.assertEqual(installed.call_args.args[:2], (site / 'src', site))

    def test_formal_build_requires_every_source_identity_field(self):
        for name in ('chromiumBase', 'sourceHead', 'chromiumTree', 'v8Tree'):
            values = dict.fromkeys(('chromiumBase', 'sourceHead', 'chromiumTree', 'v8Tree'), 'a' * 40)
            values.pop(name)
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, name):
                verify_private_inputs(Path('/unused'), Path('/unused'), values, 'apk')

    @unittest.skipUnless(sys.platform.startswith('linux') and os.geteuid() == 0,
                         'isolated Linux fixture requires two unprivileged UIDs')
    def test_distinct_accounts_cannot_change_verified_private_inputs(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            root.chmod(0o755)
            site, parent, drivers = root / 'site', root / 'build', root / 'drivers'
            site.mkdir()
            source = site / 'src'
            source.mkdir()
            snapshot_git(source, 'init', '-q')
            (source / 'BUILD.gn').write_text('verified input')
            snapshot_git(source, 'add', 'BUILD.gn')
            snapshot_git(source, '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
                         '-c', 'commit.gpgSign=false', 'commit', '-qm', 'fixture')
            (site / '.gclient').write_text("target_os = ['android']\n")
            for path in (site, *site.rglob('*')):
                os.chown(path, 24001, 24001)
            parent.mkdir(mode=0o700)
            os.chown(parent, 24002, 24002)
            drivers.mkdir()
            for name in ('android_build_snapshot.py', 'android_cipd.py'):
                shutil.copyfile(Path(__file__).with_name(name), drivers / name)
            config = root / 'gitconfig'
            config.write_text(f'[safe]\n\tdirectory = {source}\n')
            env = {**os.environ, 'PYTHONDONTWRITEBYTECODE': '1', 'GIT_CONFIG_GLOBAL': str(config)}
            command = [shutil.which('setpriv'), '--reuid=24002', '--regid=24002', '--clear-groups',
                       sys.executable, '-B', '-c',
                       'import sys;from pathlib import Path;sys.path.insert(0,sys.argv[1]);'
                       'from android_build_snapshot import create_snapshot;'
                       'print(create_snapshot(Path(sys.argv[2]),Path(sys.argv[3])))',
                       str(drivers), str(site), str(parent)]
            job = Path(subprocess.check_output(command, env=env, text=True).strip())
            maintenance = [shutil.which('setpriv'), '--reuid=24001', '--regid=24001', '--clear-groups',
                           sys.executable, '-B', '-c']
            subprocess.run([*maintenance, 'import sys;from pathlib import Path;'
                            'Path(sys.argv[1]).write_text("changed during compilation")',
                            str(source / 'BUILD.gn')], check=True, env=env)
            for operation in ('write', 'rename'):
                program = ('import sys;from pathlib import Path;p=Path(sys.argv[1]);'
                           + ('p.write_text("injected")' if operation == 'write'
                              else 'p.rename(p.with_name("replaced"))'))
                target = job / 'src/BUILD.gn' if operation == 'write' else job
                denied = subprocess.run([*maintenance, program, str(target)], env=env, capture_output=True)
                self.assertNotEqual(denied.returncode, 0)
            self.assertEqual((job / 'src/BUILD.gn').read_text(), 'verified input')
            self.assertEqual(snapshot_git(job / 'src', '-c', f'safe.directory={job / "src"}',
                                          'show', 'HEAD:BUILD.gn'), b'verified input')

    def test_copy_has_independent_objects_metadata_source_and_outputs(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            donor, private = root / 'donor', root / 'private'
            donor.mkdir()
            snapshot_git(donor, 'init', '-q')
            source = donor / 'BUILD.gn'
            source.write_text('original')
            snapshot_git(donor, 'add', 'BUILD.gn')
            snapshot_git(donor, '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
                         '-c', 'commit.gpgSign=false', 'commit', '-qm', 'fixture')
            cache = root / 'cache'
            subprocess.run(['git', 'clone', '-q', '--bare', str(donor), str(cache)], check=True)
            shared = root / 'shared'
            subprocess.run(['git', 'clone', '-q', '--shared', str(cache), str(shared)], check=True)
            sentinel = root / 'executed'
            hook = root / 'fsmonitor'
            hook.write_text(f'#!/bin/sh\ntouch "{sentinel}"\n')
            hook.chmod(0o755)
            snapshot_git(shared, 'config', 'core.fsmonitor', str(hook))
            snapshot_git(shared, 'config', 'core.hooksPath', str(root))
            (shared / 'out').mkdir()
            (shared / 'out/build.ninja').write_text('injected')
            copy_source(shared, private)
            self.assertFalse(sentinel.exists())
            self.assertFalse((private / 'out').exists())
            self.assertFalse((private / '.git/objects/info/alternates').exists())
            self.assertNotIn(b'fsmonitor', snapshot_git(private, 'config', '--local', '--list'))
            (shared / 'BUILD.gn').write_text('mutated')
            (cache / 'objects').rename(root / 'retired-objects')
            self.assertEqual((private / 'BUILD.gn').read_text(), 'original')
            self.assertEqual(snapshot_git(private, 'show', 'HEAD:BUILD.gn'), b'original')
            self.assertNotEqual((shared / 'BUILD.gn').stat().st_ino,
                                (private / 'BUILD.gn').stat().st_ino)

    def test_copy_rejects_an_escaping_input_link(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            donor = root / 'src'
            donor.mkdir()
            (donor / 'live-input').symlink_to('../maintenance')
            with self.assertRaisesRegex(ValueError, 'escapes the source'):
                copy_source(donor, root / 'private')

    def test_packaging_uses_the_build_owned_output_record(self):
        with tempfile.TemporaryDirectory() as directory:
            parent = Path(directory).resolve()
            parent.chmod(0o700)
            site = parent / 'site'
            site.mkdir()
            output = site / 'src/out/AegisAndroid'
            job = parent / 'job'
            job.mkdir(mode=0o700)
            private_out = job / 'src/out/AegisAndroid'
            private_out.mkdir(parents=True)
            record_snapshot(site, output, job, {'sourceVerified': True})
            state = retained_snapshot(site, output, parent)
            self.assertEqual(state['privateOutput'], str(private_out))
            private_out.rename(job / 'replaced')
            private_out.symlink_to(site)
            with self.assertRaisesRegex(ValueError, 'invalid private output'):
                retained_snapshot(site, output, parent)


if __name__ == '__main__':
    unittest.main()
