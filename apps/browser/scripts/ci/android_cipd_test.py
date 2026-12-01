"""Offline tests for CIPD registration, archive identity and installed payload bytes."""
import base64
import hashlib
import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch
import zipfile

import android_cipd as cipd


class AndroidCipdTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.site = Path(temp.name).resolve()
        self.subdir = cipd.BUNDLETOOLS
        self.directory = self.site / self.subdir
        self.directory.mkdir(parents=True)
        self.payload = self.directory / 'bundletool.jar'
        self.payload.write_bytes(b'fixed jar')
        self.archive = self.site / 'reference.cipd'
        self.package = 'chromium/third_party/android_build_tools/bundletool'
        with zipfile.ZipFile(self.archive, 'w') as z:
            jar = zipfile.ZipInfo('bundletool.jar')
            jar.external_attr = (stat.S_IFREG | 0o444) << 16
            z.writestr(jar, self.payload.read_bytes())
            z.writestr('.cipdpkg/manifest.json', json.dumps({'package_name': self.package}))
        instance = base64.urlsafe_b64encode(hashlib.sha256(self.archive.read_bytes()).digest() + b'\x02').decode()
        self.pin = {'package': self.package, 'instance_id': instance}
        self.archive = self.archive.rename(self.site / (instance + '.cipd'))
        self.pins = self.site / 'pins.json'
        self.pins.write_text(json.dumps({'chromiumCommit': 'a' * 40, 'depsBlob': 'b' * 40,
                                        'packages': {self.subdir: [self.pin]}}))

    def test_registered_tool_must_match_the_reference_bytes(self):
        registrations = {self.subdir: [{'pin': self.pin}]}
        def tool(argv):
            if argv[0] == 'git':
                return 'b' * 40
            self.assertEqual(argv[1], 'installed')
            Path(argv[-1]).write_text(json.dumps({'result': registrations}))
        with (patch.object(cipd, 'PINS', self.pins), patch.object(cipd, 'run_tool', side_effect=tool),
              patch.object(cipd.shutil, 'which', side_effect=lambda name: name)):
            def verify():
                return cipd.verify(self.site / 'src', 'aab', 'a' * 40, archives=self.site)
            receipt = verify()
            self.assertEqual(receipt['packages'][0]['files'], 1)
            self.assertEqual(receipt['packages'][0]['instance'], self.pin['instance_id'])
            self.payload.write_bytes(b'other jar')
            with self.assertRaisesRegex(ValueError, 'bytes differ'):
                verify()
            self.payload.write_bytes(b'fixed jar')
            registrations.clear()
            with self.assertRaisesRegex(ValueError, 'instances differ'):
                verify()

    def test_reference_archive_must_have_the_pinned_content_address(self):
        with self.archive.open('ab') as archive:
            archive.write(b'changed')
        with self.assertRaisesRegex(ValueError, 'Archive differs'):
            cipd.verify_archive(self.archive, self.directory, self.site, self.pin)

    @unittest.skipIf(os.name == 'nt', 'POSIX CIPD deployment modes')
    def test_reference_file_can_link_into_the_cipd_store_only(self):
        stored = self.site / '.cipd/pkgs/0/tool.jar'
        stored.parent.mkdir(parents=True)
        self.payload.rename(stored)
        self.payload.symlink_to(stored)
        self.assertEqual(cipd.verify_archive(self.archive, self.directory, self.site, self.pin), 1)
        self.payload.unlink()
        self.payload.symlink_to(stored.rename(self.site / 'different.jar'))
        with self.assertRaisesRegex(ValueError, 'redirected'):
            cipd.verify_archive(self.archive, self.directory, self.site, self.pin)

    def test_profiles_select_runtime_and_packaging_tools(self):
        pins = json.loads(cipd.PINS.read_text())
        for profile in ('apk', 'internal', 'aab'):
            packages = cipd.required_packages(pins, profile)
            self.assertIn('src/third_party/android_build_tools/aapt2/cipd', packages)
            self.assertIn('src/third_party/android_toolchain/ndk', packages)
            self.assertEqual(cipd.TEST_TOOLS in packages, profile == 'internal')
            self.assertEqual(cipd.BUNDLETOOLS in packages, profile == 'aab')
