"""Offline tests for local Android APK build receipts."""

from contextlib import redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import android_apk as apk


@unittest.skipUnless(os.name == 'posix', 'APK receipts use POSIX ownership and file modes')
class AndroidApkReceiptTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.source = Path(temporary.name).resolve() / 'src'
        self.output = self.source / 'out' / 'AegisAndroid'
        for directory in (self.source, self.output.parent, self.output, self.output / 'apks'):
            directory.mkdir(mode=0o700)
        self.receipt = self.output / apk.RECEIPT

    def test_seal_and_verify_receipt_binds_graph_and_staged_apk(self):
        inputs = {'args.gn': b'is_debug = false\n', 'build.ninja': b'# build graph\n',
                  apk.APK: b'fixture APK'}
        for name, content in inputs.items():
            path = self.output / name
            path.write_bytes(content)
            path.chmod(0o600)
        staged = self.source.parent / 'staged.apk'
        staged.write_bytes(inputs[apk.APK])
        staged.chmod(0o600)
        identity = {'kind': 'aegis-local-apk-build'}
        directories = {'sourceDirectory': apk.directory_identity(self.source),
                       'outputDirectory': apk.directory_identity(self.output)}
        apk.write_receipt(self.receipt, {**identity, **directories, 'state': 'building'})
        command = [str(self.source), str(self.output)]
        verify = ['android_apk.py', 'verify', *command, '--staged', str(staged)]
        with (patch.object(apk, 'source_identity', return_value=identity),
              patch.object(apk, 'site_lock_mode', return_value='exclusive'),
              patch.object(apk, 'check_site_lock')):
            with patch.object(sys, 'argv', verify), self.assertRaisesRegex(ValueError, 'receipt is not built'):
                apk.main()
            with patch.object(sys, 'argv', ['android_apk.py', 'seal', *command]):
                apk.main()
            self.assertEqual(apk.read_receipt(self.receipt), {
                **identity, **directories, 'state': 'built',
                'sha256': {name: hashlib.sha256(content).hexdigest() for name, content in inputs.items()},
            })
            with patch.object(sys, 'argv', verify), redirect_stdout(io.StringIO()) as stdout:
                apk.main()
            self.assertEqual(stdout.getvalue().strip(), hashlib.sha256(self.receipt.read_bytes()).hexdigest())
            for path in (staged, self.output / 'build.ninja'):
                with self.subTest(path=path.name):
                    original = path.read_bytes()
                    path.write_bytes(b'changed')
                    with patch.object(sys, 'argv', verify), self.assertRaisesRegex(ValueError, 'does not match the build receipt'):
                        apk.main()
                    path.write_bytes(original)

    def test_read_rejects_malformed_json(self):
        self.receipt.write_text('{"state":', encoding='utf-8')
        self.receipt.chmod(0o600)
        with self.assertRaises(json.JSONDecodeError):
            apk.read_receipt(self.receipt)

    def test_read_rejects_writable_or_shared_receipt(self):
        apk.write_receipt(self.receipt, {'state': 'built'})
        self.receipt.chmod(0o620)
        with self.assertRaisesRegex(ValueError, 'Untrusted Android APK build receipt'):
            apk.read_receipt(self.receipt)
        self.receipt.chmod(0o600)
        os.link(self.receipt, self.output / 'shared-receipt.json')
        with self.assertRaisesRegex(ValueError, 'Untrusted Android APK build receipt'):
            apk.read_receipt(self.receipt)


if __name__ == '__main__':
    unittest.main()
