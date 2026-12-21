"""Regressions for importing maintenance-owned inputs as private build data."""
from pathlib import Path
import copy
from contextlib import ExitStack, nullcontext
import os
import subprocess
import tempfile
import shutil
import sys
import textwrap
import hashlib
import importlib.util
import json
import unittest
import zipfile
import time
from unittest.mock import call, patch, Mock
from types import SimpleNamespace
import android_build_snapshot as snapshots

from android_build_snapshot import copy_source, copy_regular, create_snapshot, run_build
from android_build_snapshot import snapshot_git, record_snapshot, retained_snapshot, verify_private_inputs
from android_build_snapshot import payload_digest, validate_gcs_receipt
from android_build_snapshot import retire_snapshot, registry_path

GCLIENT_ARGS = 'src/build/config/gclient_args.gni'
GCLIENT_ARGS_BYTES = b'fixture_android_enabled = true\n'
LASTCHANGE = 'src/build/util/LASTCHANGE'
DAWN_VERSION = 'src/gpu/webgpu/DAWN_VERSION'
BUNDLETOOL_BYTES = b'inert bundletool fixture'
# Linux x64 archive from the Chromium 158 DEPS pin. The payload below is synthetic.
HOST_SYSROOT = {
    'destination': 'src/build/linux/debian_bullseye_amd64-sysroot',
    'bucket': 'chrome-linux-sysroot', 'role': 'host-sysroot',
    'objectName': 'f851add76bdae472fb6c94b4f920bc4a132d85ac607951391297f636af7e934e',
    'sha256': 'f851add76bdae472fb6c94b4f920bc4a132d85ac607951391297f636af7e934e',
    'generation': 1792192152972543, 'size': 19314716,
}


def write_generated_files(job):
    generated = {}
    for name in sorted(snapshots.REQUIRED_GENERATED_FILES):
        path = job / name
        path.parent.mkdir(parents=True, exist_ok=True)
        data = GCLIENT_ARGS_BYTES if name == GCLIENT_ARGS else f'fixture for {name}\n'.encode()
        path.write_bytes(data)
        path.chmod(0o644)
        generated[name] = hashlib.sha256(data).hexdigest()
    return generated


def run_build_shell_fixture(script, tools, env, *args, cwd=None):
    # Use fixture stubs and system utilities with a stable locale, without
    # inheriting runner tool wrappers or startup hooks such as BASH_ENV.
    return subprocess.run(['bash', str(script), *args], cwd=cwd,
                          env={**env, 'PATH': os.pathsep.join((str(tools), os.defpath)),
                               'LC_ALL': 'C', 'TMPDIR': str(tools.parent)},
                          capture_output=True, encoding='utf-8', errors='backslashreplace')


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


@unittest.skipUnless(os.name == 'posix', 'Android snapshots use POSIX account isolation')
class SnapshotTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._fixture_cache_dir = tempfile.TemporaryDirectory(prefix='aegis-snapshot-templates-')
        cls._fixture_cache_root = Path(cls._fixture_cache_dir.name).resolve()
        cls._fixture_cache_root.chmod(0o700)
        cls._registered_template = None
        cls._private_templates = {}

    @classmethod
    def tearDownClass(cls):
        try:
            for attempt in range(3):
                try:
                    cls._fixture_cache_dir.cleanup()
                    break
                except OSError:
                    if attempt == 2 or not Path(cls._fixture_cache_dir.name).exists():
                        if Path(cls._fixture_cache_dir.name).exists():
                            raise
                        break
                    time.sleep(0.05)
        finally:
            super().tearDownClass()
    @unittest.skipUnless(sys.platform.startswith('linux') and os.geteuid() == 0,
                         'Linux root fixture for real Node/Python CLI and protected split UIDs')
    def test_real_node_cli_rejects_missing_provider_forged_seal_and_unheld_fd8(self):
        import fcntl
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            root.chmod(0o755)
            data = root / 'fixtures'
            data.mkdir(mode=0o700)
            fixture = self.private_fixture(data)
            fixture.identities.update(platform='android', patchDirectory='patches-android')
            output = fixture.site / 'src/out/AegisAndroid'
            private_out = fixture.job / 'src/out/AegisAndroid'
            private_out.mkdir(parents=True)
            with self.verification_environment(fixture), patch('android_build_snapshot.check_site_lock'):
                verified = verify_private_inputs(fixture.job, fixture.site, fixture.identities, 'apk')
                snapshots.seal_private_inputs(fixture.job, verified)
            record_snapshot(fixture.site, output, fixture.job, verified)
            storage = root / 'private'
            storage.mkdir(mode=0o700)
            job = fixture.job.rename(storage / fixture.job.name)
            registry = registry_path(fixture.site, output, data).rename(
                storage / registry_path(fixture.site, output, data).name)
            record = json.loads(registry.read_bytes())
            record.update(job=str(job), privateOutput=str(job / 'src/out/AegisAndroid'))
            registry.write_text(json.dumps(record))
            provenance = snapshots.private_provenance_path(fixture.site, output)
            proof = json.loads(provenance.read_bytes())
            proof['privateRoot'] = str(storage)
            proof['publication'] = record
            provenance.write_text(json.dumps(proof))
            coordination = provenance.parent
            os.chown(coordination, 24002, 24003)
            coordination.chmod(0o755)
            os.chown(provenance, 24002, 24003)
            for path in (storage, *storage.rglob('*')):
                os.chown(path, 24002, 24003, follow_symlinks=False)
            for path in (fixture.site / 'src', *(fixture.site / 'src').rglob('*')):
                os.chown(path, 24001, 24003, follow_symlinks=False)
            data.chmod(0o755)
            lock = fixture.site / '.aegis-cipd.lock'
            os.chown(lock, 24002, 24003)
            lock.chmod(0o660)
            registration = fixture.site / '.aegis-android-site.json'
            registration.write_text(json.dumps({'schemaVersion': 1, 'siteId': 'a' * 32,
                'syncUid': 24001, 'buildUid': 24002, 'coordinationInode': coordination.stat().st_ino,
                'lockInode': lock.stat().st_ino}))
            registration.chmod(0o644)
            artifact = storage / 'synthetic.apk'
            artifact.write_bytes(b'synthetic staged APK')
            os.chown(artifact, 24002, 24003)
            browser = self.cli_browser(root / 'product-without-provider', include_candidate=False)
            (browser / 'scripts/ci/candidate.py').write_text('"""Fixture driver without the private input provider."""\n')
            command = ['node', str(browser / 'scripts/write-build-identity.mjs'),
                '--phase', 'snapshot', '--out-dir', str(job / 'src/out/AegisAndroid'),
                '--output', str(storage / 'identity.json'), '--artifact-root', str(storage),
                '--artifact', str(artifact), '--android-site', str(fixture.site),
                '--android-output', str(output), '--android-private-root', str(storage)]
            environment = {**os.environ, 'CHROMIUM_SRC': str(job / 'src'), 'AEGIS_IDENTITY_TARGET': 'android'}

            def builder():
                os.setgroups([24003])
                os.setgid(24002)
                os.setuid(24002)

            def run(descriptor=None):
                argv = command if descriptor is None else ['bash', '-c',
                    'exec 8<&"$1"; shift; exec "$@"', 'fixture', str(descriptor), *command]
                return subprocess.run(argv, cwd=root, env=environment, preexec_fn=builder,
                    pass_fds=() if descriptor is None else (descriptor,), capture_output=True, text=True)

            with lock.open('rb') as stream:
                for mode in (fcntl.LOCK_SH, fcntl.LOCK_EX):
                    fcntl.flock(stream, mode)
                    result = run(stream.fileno())
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn('versioned recursive dependency verifier', result.stderr)
                    with lock.open('rb') as probe, self.assertRaises(BlockingIOError):
                        fcntl.flock(probe, (fcntl.LOCK_SH if mode == fcntl.LOCK_EX else fcntl.LOCK_EX)
                                    | fcntl.LOCK_NB)
                fcntl.flock(stream, fcntl.LOCK_SH)
                saved = registry.read_bytes()
                saved_provenance = provenance.read_bytes()
                record['verified']['sourceHead'] = '0' * 40
                registry.write_text(json.dumps(record))
                provenance.write_text(json.dumps(proof))
                result = run(stream.fileno())
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('seal is inconsistent', result.stderr)
                registry.write_bytes(saved)
                provenance.write_bytes(saved_provenance)
                fcntl.flock(stream, fcntl.LOCK_UN)
                result = run(stream.fileno())
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('no verifiable flock', result.stderr)
            result = run()
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('private Android identity failed', result.stderr)
            self.assertFalse((storage / 'identity.json').exists())

        self.exercise_retained_apk_clis()

    def cli_browser(self, product, *, include_candidate=True):
        browser = product / 'apps/browser'
        drivers = Path(__file__).resolve().parents[2]
        for name in ('scripts/status.sh', 'scripts/common.sh', 'scripts/patch-lineage.mjs',
                     'scripts/aegis-mac-app.mjs', 'scripts/android-build-profile.sh',
                     'scripts/apply-patches.sh', 'scripts/build-android.sh', 'scripts/build-android-access-core.sh',
                     'scripts/package-android.sh', 'scripts/write-build-identity.mjs', 'scripts/release-contract.py',
                     'scripts/macos_sparkle.py', 'scripts/android_version.py',
                     'scripts/verify-build-source.py',
                     'scripts/ci/android_apk.py', 'scripts/ci/android_build_snapshot.py', 'scripts/ci/android_cipd.py',
                     'config/source-identity-excludes'):
            destination = browser / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(drivers / name, destination)
        if include_candidate:
            shutil.copyfile(drivers / 'scripts/ci/candidate.py', browser / 'scripts/ci/candidate.py')
        (browser / 'args').mkdir()
        return browser

    def cli_commit(self, repository, subject):
        snapshot_git(repository, 'add', '--all')
        snapshot_git(repository, '-c', 'gc.auto=0', '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
                     'commit', '--no-gpg-sign', '-qm', subject)
        return snapshot_git(repository, 'rev-parse', 'HEAD').decode().strip()

    def cli_patch_source(self, source, patches, version, *, android_version_header=None):
        v8 = source / 'v8'
        v8.mkdir(parents=True)
        for repository in (source, v8):
            snapshot_git(repository, 'init', '-q')
            (repository / 'BUILD.gn').write_text(version + '\n')
        v8_base = self.cli_commit(v8, 'base')
        snapshot_git(source, 'update-index', '--add', '--cacheinfo', f'160000,{v8_base},v8')
        ignored = ('/out/', '/buildtools/', '/third_party/', HOST_SYSROOT['destination'][3:] + '/', *(
            '/' + name.removeprefix('src/') for name in sorted(snapshots.REQUIRED_GENERATED_FILES)))
        (source / '.gitignore').write_text('\n'.join(ignored) + '\n')
        base = self.cli_commit(source, 'base')
        snapshot_git(source, 'tag', version)
        if android_version_header is not None:
            header = source / 'chrome/browser/ui/webui/help/aegis_github_update.h'
            header.parent.mkdir(parents=True)
            header.write_text(android_version_header, encoding='utf-8')
        for repository, directory, label in ((source, patches, 'Chromium'), (v8, patches / 'v8', 'V8')):
            (repository / 'BUILD.gn').write_text(f'{version} {label} patch\n')
            self.cli_commit(repository, f'{label} patch')
            directory.mkdir(parents=True)
            patch_name = '0001-fixture.patch'
            (directory / patch_name).write_bytes(snapshot_git(repository, 'format-patch', '-1', '--stdout', '--full-index'))
            (directory / 'series').write_text(patch_name + '\n')
        return base

    def cli_environment(self):
        environment = dict(os.environ, PYTHONDONTWRITEBYTECODE='1', GIT_ALLOW_PROTOCOL='', GIT_NO_LAZY_FETCH='1')
        for name in ('CHROMIUM_SRC', 'OUT_DIR', 'DIST_DIR', 'AEGIS_STATUS_SOURCE_ONLY',
                     'AEGIS_CHROMIUM_SITE_LOCK_FD', 'AEGIS_CHROMIUM_SITE_LOCK_MODE',
                     'AEGIS_DEV_OUT', 'AEGIS_RELEASE_OUT', 'AEGIS_SKIP_OVERLAY_CHECK', 'AEGIS_EXPECTED_PATCH_COUNT',
                     'AEGIS_OVERLAY_DIR', 'AEGIS_PATCH_DIR', 'AEGIS_SERIES_FILE', 'AEGIS_V8_PATCH_DIR',
                     'AEGIS_V8_SERIES_FILE', 'AEGIS_ANDROID_PRIVATE_BUILD_ROOT', 'AEGIS_ALLOW_DIRTY_IDENTITY',
                     'AEGIS_PACKAGE_VERSION'):
            environment.pop(name, None)
        return environment

    def test_status_cli_accepts_custom_desktop_output(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            browser = self.cli_browser(root / 'product')
            site = root / 'desktop'
            source = site / 'src'
            version = '158.0.8127.89'
            base = self.cli_patch_source(source, browser / 'patches', version)
            (browser / 'CHROMIUM_VERSION').write_text(version + '\n')
            (browser / 'CHROMIUM_COMMIT').write_text(base + '\n')
            (browser / 'overlay').mkdir()
            shutil.copyfile(source / 'BUILD.gn', browser / 'overlay/BUILD.gn')
            custom = source / 'out/CustomDesktop'
            binary = custom / ('Aegis Browser.app/Contents/MacOS/Aegis Browser'
                               if sys.platform == 'darwin' else 'chrome')
            binary.parent.mkdir(parents=True)
            args = 'is_component_build = true\n'
            (browser / 'args/aegis.gn').write_text(args)
            (custom / 'args.gn').write_text(args)
            shutil.copyfile(sys.executable, binary)
            binary.chmod(0o755)
            future = time.time() + 86400
            os.utime(binary, (future, future))
            environment = dict(self.cli_environment(), CHROMIUM_ROOT=str(site), OUT_DIR=str(custom))
            result = subprocess.run(['bash', str(browser / 'scripts/status.sh')], env=environment,
                                    capture_output=True, text=True)
            log = result.stdout + result.stderr
            self.assertEqual(result.returncode, 0, log)
            self.assertIn(base, log)
            self.assertIn('开发桌面产物 GN 参数匹配', log)
            self.assertIn('overlay 与 checkout 内容一致', log)
            self.assertNotIn('ChromePublic.apk', log)
            self.assertFalse((custom / 'apks').exists())

    def exercise_retained_apk_clis(self):
        """Run from the mandatory Linux split-account fixture with real CLI drivers."""
        import base64
        import fcntl

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            root.chmod(0o755)
            product, site, storage = (root / name for name in ('product', 'registered', 'storage'))
            browser = self.cli_browser(product)
            storage.mkdir(mode=0o700)
            job = storage / 'android-build-cli'
            job.mkdir(mode=0o700)
            source = job / 'src'
            version = '158.0.8127.92'
            product_version = '7.5.0.346'
            version_name = 'Ver 7.5 (346)'
            version_code = 2007000346
            base = self.cli_patch_source(
                source, browser / 'patches-android', version,
                android_version_header=(f'inline constexpr char kProductVersion[] = "{product_version}";\n'
                                        f'inline constexpr char kProductVersionLabel[] = "{version_name}";\n'))
            generated = write_generated_files(job)
            output = site / 'src/out/AegisAndroid-2'
            private_out = source / 'out' / output.name
            apk = private_out / 'apks/ChromePublic.apk'
            apk.parent.mkdir(parents=True)
            public_apk = output / 'apks/ChromePublic.apk'
            public_apk.parent.mkdir(parents=True)
            with zipfile.ZipFile(apk, 'w') as archive:
                archive.writestr('synthetic', 'retained private artifact')
            public_apk.write_bytes(b'stale public artifact')
            args_template = browser / 'args/aegis-android.gn'
            args_template.write_text(
                'target_os = "android"\ntarget_cpu = "arm64"\n'
                f'android_override_version_name = "{version_name}"\n'
                f'android_override_version_code = "{version_code}"\n', encoding='utf-8')
            args = private_out / 'args.gn'
            shutil.copyfile(args_template, args)
            (private_out / 'build.ninja').write_text('# synthetic retained build graph\n')
            (browser / 'ci-pins').mkdir()
            (browser / 'ci-pins/android.json').write_text(json.dumps({
                'version': version, 'commit': base, 'patchDirectory': 'patches-android',
            }))
            (browser / 'CHROMIUM_VERSION').write_text('158.0.8127.89\n')

            # The retained reader executes the real verifier, registry, and
            # identity writer. Only the missing #444 provider is supplied here,
            # through a trusted file in this fixture's own clean product repo.
            candidate = browser / 'scripts/ci/candidate.py'
            with candidate.open('a') as stream:
                stream.write(textwrap.dedent("""

                    ANDROID_PRIVATE_INPUTS_API = 2

                    def admit_android_sync(*args, **options):
                        raise AssertionError('Retained verification must not re-admit the donor')

                    def verify_android_private_gcs(*args, **options):
                        raise AssertionError('Retained verification must not restage archives')

                    def verify_android_private_deps(job, *, admission, browser, product_commit):
                        from ci.android_build_snapshot import receipt_admission_binding, receipt_digest, source_identity
                        source = (job / 'src').stat()
                        for path, revision in admission['gitDependencies'].items():
                            if git(job / path, 'rev-parse', 'HEAD') != revision or git(job / path, 'status', '--porcelain'):
                                raise ValueError('Fixture dependency differs from its admitted revision')
                        return {**receipt_admission_binding(admission),
                                **source_identity(job), 'schemaVersion': 1, 'productCommit': product_commit,
                                'privateSourceDevice': source.st_dev, 'privateSourceInode': source.st_ino,
                                'gitDependenciesSha256': receipt_digest(admission['gitDependencies'])}
                    """))

            def tool(path, body):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text('#!/bin/sh\n' + body + '\n')
                path.chmod(0o755)

            gn = source / 'buildtools/linux64/gn'
            tool(gn, 'if [ "$1" = format ]; then exec cat; fi\necho "GN fixture"')
            ninja = source / 'third_party/ninja/ninja'
            tool(ninja, 'echo "Ninja fixture"')
            aapt = source / 'third_party/android_build_tools/aapt2/cipd/aapt2'
            tool(aapt, textwrap.dedent(f"""\
                set -eu
                [ "$#" -eq 3 ] && [ "$1" = dump ] && [ "$2" = badging ] && [ -f "$3" ] || exit 2
                cat <<'BADGING'
                package: name='com.gcsa.aegis' versionCode='{version_code}' versionName='{version_name}'
                native-code: 'arm64-v8a'
                BADGING"""))
            compiler = source / 'third_party/llvm-build/Release+Asserts'
            tool(compiler / 'bin/clang', 'echo "Clang fixture"')
            tool(compiler / 'bin/ld.lld', 'echo "LLD fixture"')
            dependency = source / 'third_party/dependency'
            dependency.mkdir()
            snapshot_git(dependency, 'init', '-q')
            (dependency / 'README').write_text('Pinned fixture dependency')
            dependency_head = self.cli_commit(dependency, 'dependency')
            pins, packages = {}, []
            for name, binary in (('gn', gn), ('aapt2', aapt), ('ninja', ninja)):
                destination = binary.parent.relative_to(job).as_posix()
                package = 'fixture/' + name
                instance = base64.urlsafe_b64encode(hashlib.sha256(binary.read_bytes()).digest() + b'\x02').decode()
                pins[destination] = [{'package': package, 'instance_id': instance, 'version': instance}]
                packages.append({'directory': destination, 'package': package, 'instance': instance, 'files': 1})
            (browser / 'ci-pins/android-cipd-linux-amd64.json').write_text(json.dumps({
                'chromiumCommit': base, 'depsBlob': 'a' * 40, 'packages': pins,
            }))
            (browser / 'config/android-cipd-build-inputs.json').write_text(json.dumps({
                directory: [pin['package'] for pin in entries] for directory, entries in pins.items()
            }))
            snapshot_git(product, 'init', '-q')
            product_head = self.cli_commit(product, 'synthetic APK product')

            # Bind to the old source inode, then rotate it and replace the sync
            # files. All positive reads must use the independent retained job.
            donor = site / 'src'
            file = site / '.gclient'
            file.write_text("target_os = ['android']\n")
            shutil.copyfile(file, job / '.gclient')
            sync_receipt = site / '.aegis-android-sync-architecture'
            sync_receipt.write_text('old sync receipt')
            lease = site / '.aegis-cipd.lock'
            lease.touch()
            site_id = 'a' * 32
            coordination = site / ('.aegis-producer-site-' + site_id)
            coordination.mkdir(mode=0o755)
            identities = snapshots.source_identity(job)
            admission = {'schemaVersion': 1, 'siteId': site_id, 'productCommit': product_head,
                         'chromiumBase': base, 'donorHead': base, 'donorV8Head': 'f' * 40,
                         'sourceDevice': donor.stat().st_dev, 'sourceInode': donor.stat().st_ino,
                         'syncHostCpu': 'x64', 'syncConfigSha256': 'b' * 64,
                         'gclientSha256': hashlib.sha256(file.read_bytes()).hexdigest(),
                         'gclientArgsSha256': generated[GCLIENT_ARGS], 'generatedFiles': generated,
                         'gitDependencies': {'src/third_party/dependency': dependency_head},
                         'syncReceiptSha256': hashlib.sha256(sync_receipt.read_bytes()).hexdigest()}
            gcs = self.compiler_fixture(job, admission, {
                'clang': 'src/third_party/llvm-build/Release+Asserts/bin',
                'clang-runtime': 'src/third_party/llvm-build/Release+Asserts/lib',
                'rust': 'src/third_party/rust-toolchain',
            })
            binding = {**snapshots.receipt_admission_binding(admission), **identities,
                       'privateSourceDevice': source.stat().st_dev, 'privateSourceInode': source.stat().st_ino,
                       'schemaVersion': 1}
            gcs.update(binding)
            gcs['verifiedGcsSha256'] = snapshots.receipt_digest({k: v for k, v in gcs.items() if k != 'verifiedGcsSha256'})
            inventory = {'receiptKind': 'tool-inventory', 'chromiumCommit': base, 'sourceHead': base,
                         'profile': 'apk', 'packages': packages, 'verifiedCipdSha256': snapshots.receipt_digest(packages)}
            inputs = {**binding, 'receiptKind': 'build-inputs', 'profile': 'apk',
                      'platform': 'android', 'patchDirectory': 'patches-android',
                      'gitDependenciesSha256': snapshots.receipt_digest(admission['gitDependencies']),
                      'cipdReceipt': inventory, 'verifiedCipdSha256': inventory['verifiedCipdSha256'],
                      'gcsReceipt': gcs, 'verifiedGcsSha256': gcs['verifiedGcsSha256'],
                      'privateCipdPayloadSha256': payload_digest(job, pins)}
            origin = job / 'origin.json'
            origin.write_text(json.dumps({**binding, 'site': str(site), 'syncAdmission': admission,
                                          'buildProfile': 'apk'}))
            origin.chmod(0o600)
            snapshots.seal_private_inputs(job, inputs)
            record = record_snapshot(site, output, job, inputs)
            registry = registry_path(site, output, storage)
            provenance = snapshots.private_provenance_path(site, output)
            proof = json.loads(provenance.read_bytes())
            previous = donor.rename(site / 'src.next')
            public_apk = previous / public_apk.relative_to(donor)
            (donor / 'out' / output.name).mkdir(parents=True)
            (donor / 'BUILD.gn').write_text('different live donor')
            file.write_text('different live gclient')
            sync_receipt.write_text('different live sync receipt')
            home = root / 'builder-home'
            home.mkdir()
            config = home / '.gitconfig'
            config.write_text(f'[safe]\n\tdirectory = {product}\n')
            distribution = root / 'distribution'
            distribution.mkdir()
            for path in (storage, *storage.rglob('*'), coordination, provenance, home, distribution, lease):
                os.chown(path, 24002, 24003)
            for checkout in (donor, previous):
                for path in (checkout, *checkout.rglob('*')):
                    os.chown(path, 24001, 24003)
            (site / '.aegis-android-site.json').write_text(json.dumps({
                'schemaVersion': 1, 'siteId': site_id, 'syncUid': 24001, 'buildUid': 24002,
                'coordinationInode': coordination.stat().st_ino, 'lockInode': lease.stat().st_ino,
            }))
            # Keep the registered site and lock inodes but hide the historical name.
            historical = site
            site = historical.rename(root / 'current registered view')
            self.assertFalse(historical.exists())
            alias = root / 'registered alias'
            alias.symlink_to(site, target_is_directory=True)
            donor, previous, public_apk, lease, provenance = (
                site / path.relative_to(historical) for path in (donor, previous, public_apk, lease, provenance))
            future = time.time() + 86400
            os.utime(apk, (future, future))

            environment = dict(self.cli_environment(), HOME=str(home), CHROMIUM_ROOT=str(alias),
                               OUT_DIR=str(alias) + '/./src/out/' + output.name,
                               GIT_CONFIG_GLOBAL=str(config), GIT_CONFIG_NOSYSTEM='1',
                               AEGIS_ANDROID_PRIVATE_BUILD_ROOT=str(storage), CUSTOM_CIPD_CLIENT='/bin/false')

            def builder():
                os.setgroups([24003])
                os.setgid(24002)
                os.setuid(24002)

            def product_git(*args):
                return subprocess.check_output(['git', *args], cwd=product, env=environment,
                                               preexec_fn=builder).strip()

            self.assertEqual(product_git('status', '--porcelain'), b'')

            def invoke(script, *args, config=None, descriptor=None, expected=None):
                command_env = environment if config is None else {**environment, **config}
                inherited = () if descriptor is None else (descriptor,)
                result = subprocess.run(['bash', str(browser / 'scripts' / script), *args], cwd=root,
                                        env=command_env, pass_fds=inherited, preexec_fn=builder,
                                        capture_output=True, text=True)
                log = result.stdout + result.stderr
                if expected is None:
                    self.assertEqual(result.returncode, 0, log)
                else:
                    self.assertNotEqual(result.returncode, 0, log)
                    self.assertIn(expected, log)
                return log

            def status(expected=None, **options):
                return invoke('status.sh', '--android', expected=expected, **options)

            def package(checkout, destination, expected=None, selector=None):
                return invoke('package-android.sh', expected=expected, config={
                    'CHROMIUM_SRC': str(checkout), 'OUT_DIR': str(checkout / 'out' / output.name) if selector is None else selector,
                    'DIST_DIR': str(destination),
                })

            with lease.open('rb') as writer:
                fcntl.flock(writer, fcntl.LOCK_EX)
                status('site read lease unavailable')
                log = status(config={'AEGIS_CHROMIUM_SITE_LOCK_FD': str(writer.fileno())}, descriptor=writer.fileno())
                self.assertIn('Android APK', log)
                with lease.open('rb') as reader, self.assertRaises(BlockingIOError):
                    fcntl.flock(reader, fcntl.LOCK_SH | fcntl.LOCK_NB)
            log = status()
            self.assertIn(str(source), log)
            self.assertIn(base, log)
            self.assertIn('Android APK', log)
            self.assertNotIn('overlay', log)
            config.write_text('[safe]\n\tdirectory = *\n')
            status('dubious ownership')
            config.write_text(f'[safe]\n\tdirectory = {product}\n')

            for name, checkout in (('current', alias / 'src'), ('rotated', alias / 'src.next')):
                dest = distribution / name
                package(checkout, dest)
                self.assertEqual((dest / 'GCSA-aegis.apk').read_bytes(), apk.read_bytes())
                self.assertEqual(len(list(dest.iterdir())), 4)
                identity_path, = dest.glob('*.build-identity.json')
                identity = json.loads(identity_path.read_bytes())
                self.assertEqual(identity['source']['root']['sha'], product_head)
                self.assertEqual(identity['source']['privateAndroid']['inputSealSha256'], snapshots.receipt_digest(inputs))
                named_apk = f'GCSA-aegis-{product_version}-chromium-{version}-android-arm64.apk'
                self.assertEqual((dest / named_apk).read_bytes(), apk.read_bytes())
                for entry in identity['artifacts']:
                    self.assertEqual(entry['androidManifest'], {
                        'applicationId': 'com.gcsa.aegis', 'versionName': version_name,
                        'versionCode': version_code, 'abi': 'arm64-v8a',
                    })

            actual_aapt = aapt.read_bytes()
            aapt.write_bytes(b'tampered aapt2')
            try:
                dest = distribution / 'tampered-aapt-dist'
                package(previous, dest, 'Private CIPD payload changed')
                self.assertFalse(dest.exists())
            finally:
                aapt.write_bytes(actual_aapt)

            package(previous, donor / 'out/new-dist', 'DIST_DIR must not overlap')
            self.assertFalse((donor / 'out/new-dist').exists())
            self.assertEqual(public_apk.read_bytes(), b'stale public artifact')

            for path, diagnostic in ((origin, 'origin.json'), (registry, None), (provenance, 'live retained provenance'),
                                     (apk, 'private artifact unavailable'), (args, 'args.gn')):
                with self.subTest(missing=path.name):
                    saved = path.rename(path.with_suffix('.saved'))
                    try:
                        status(diagnostic)
                        if path == origin:
                            dest = distribution / 'no-origin'
                            package(previous, dest, 'origin.json')
                            self.assertFalse(dest.exists())
                    finally:
                        saved.rename(path)
            status('Restore AEGIS_ANDROID_PRIVATE_BUILD_ROOT', config={'AEGIS_ANDROID_PRIVATE_BUILD_ROOT': ''})
            status('physical direct child',
                   config={'OUT_DIR': str(alias / 'src/out/nested' / output.name)})

            sealed_origin = origin.read_bytes()
            for changes, diagnostic in (({'profile': 'internal'}, 'another profile'),
                                        ({'sourceHead': '0' * 40},
                                         'Private input receipt differs from the admitted sourceHead'),
                                        ({'patchDirectory': 'other'}, 'sealed source: patchDirectory'),
                                        ({'verifiedCipdSha256': 'e' * 64}, 'CIPD receipt differs')):
                with self.subTest(changes=changes):
                    updated = {**inputs, **changes}
                    publication = {**record, 'verified': updated}
                    registry.write_text(json.dumps(publication))
                    provenance.write_text(json.dumps({**proof, 'publication': publication}))
                    status('seal is inconsistent')
                    context = json.loads(sealed_origin)
                    context.update(buildInputs=updated, buildInputsSha256=snapshots.receipt_digest(updated))
                    origin.write_text(json.dumps(context))
                    status(diagnostic)
            registry.write_text(json.dumps(record))
            provenance.write_text(json.dumps(proof))
            origin.write_bytes(sealed_origin)
            origin.write_text(json.dumps({**json.loads(sealed_origin), 'donorHead': '0' * 40}))
            status('origin differs from the admitted donor')
            origin.write_bytes(sealed_origin)
            origin.chmod(0o622)
            status('context must belong exclusively')
            origin.chmod(0o600)

            actual_gn = gn.read_bytes()
            gn.write_bytes(b'tampered')
            status('Private CIPD payload changed')
            gn.write_bytes(actual_gn)
            binary = compiler / 'bin/clang'
            actual_clang = binary.read_bytes()
            binary.write_bytes(b'tampered')
            status('Private GCS payload differs')
            binary.write_bytes(actual_clang)
            snapshot_git(product, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
                         'commit', '--no-gpg-sign', '--allow-empty', '-qm', 'changed product')
            status('sync admission differs from this product or site')
            snapshot_git(product, 'reset', '--hard', product_head)
            self.assertEqual(product_git('status', '--porcelain'), b'')

            args.write_text('target_os = "linux"\n')
            status('args.gn')
            shutil.copyfile(args_template, args)
            os.utime(apk, (1, 1))
            status('Android APK 早于 checkout HEAD')
            os.utime(apk, (future, future))
            status()

    def test_initial_context_is_exclusive_0600_and_readable_before_sealing(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            fixture = self.private_fixture(root)
            package = fixture.site / 'src/buildtools/linux64'
            package.mkdir(parents=True)
            (package / 'gn').write_bytes(b'unverified fixture tool')
            (package.parent / 'unselected').mkdir()
            (package.parent / 'unselected/keep').touch()
            donor = fixture.site / 'src'
            dependency = donor / 'third_party/selected'
            nested = dependency / 'pinned-child'
            for repository in (dependency, nested, donor / 'third_party/unselected'):
                repository.mkdir(parents=True, exist_ok=True)
                snapshot_git(repository, 'init', '-q')
                (repository / '.gitignore').write_text('/__pycache__/\n/local.cache\n')
                (repository / 'README').write_text('fixture dependency')
                revision = self.cli_commit(repository, 'dependency')
                if repository in (dependency, nested):
                    fixture.admission['gitDependencies']['src/' + str(repository.relative_to(donor))] = revision
                (repository / 'local.cache').write_bytes(b'synthetic cache')
                (repository / '__pycache__').mkdir()
                (repository / '__pycache__/data.pyc').write_bytes(b'synthetic bytecode')
            parent = root / 'new-private'
            parent.mkdir(mode=0o700)
            previous = os.umask(0o002)
            try:
                with (self.verification_environment(fixture),
                      patch('android_build_snapshot.private_job_directory', side_effect=Path),
                      patch('android_build_snapshot.os.geteuid', return_value=12345),
                      patch('android_build_snapshot.scoped_git_trust', return_value=['-c', 'safe.directory=', '-c', 'fixture']),
                      patch('android_build_snapshot.check_site_lock')):
                    job = create_snapshot(fixture.site, parent, minimum_free_gib=0,
                                          admission=fixture.admission)
                context = snapshots.read_private_context(job)
                self.assertEqual((job / 'origin.json').stat().st_mode & 0o777, 0o600)
                self.assertEqual(context['syncAdmission'], fixture.admission)
                self.assertEqual(context['buildProfile'], 'apk')
                binding = context['privateStorage']
                marker = job.parent / snapshots.storage_marker(binding)
                self.assertEqual(marker.stat().st_ino, binding['markerInode'])
                self.assertEqual(marker.stat().st_mode & 0o777, 0o700)
                self.assertNotIn('buildInputs', context)
                self.assertFalse((job / 'src/buildtools/linux64').exists())
                self.assertFalse((job / 'src/buildtools/unselected').exists())
                self.assertFalse((job / 'src/third_party/unselected').exists())
                for destination in snapshots.selected_gcs_destinations(fixture.admission):
                    self.assertFalse((job / destination).exists())
                for path, revision in fixture.admission['gitDependencies'].items():
                    self.assertEqual(snapshot_git(job / path, 'rev-parse', 'HEAD').decode().strip(), revision)
                    self.assertTrue((job / path / 'README').is_file())
                    self.assertFalse((job / path / 'local.cache').exists())
                    self.assertFalse((job / path / '__pycache__').exists())
                for path in fixture.admission['generatedFiles']:
                    self.assertEqual((job / path).read_bytes(), (fixture.site / path).read_bytes())
                self.assertEqual((job.stat().st_mode & 0o777, (job / 'src').stat().st_mode & 0o777),
                                 (0o700, 0o700))
            finally:
                os.umask(previous)

    def test_output_records_refuse_rebuild_before_copy_and_preserve_all_bytes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            fixture = self.private_fixture(root)
            output = fixture.site / 'src/out/AegisAndroid'
            apk = fixture.job / 'src/out/AegisAndroid/apks/ChromePublic.apk'
            apk.parent.mkdir(parents=True)
            apk.write_bytes(b'previous retained APK')
            record_snapshot(fixture.site, output, fixture.job, fixture.identities)
            registry = registry_path(fixture.site, output, root)
            provenance = snapshots.private_provenance_path(fixture.site, output)
            before = {path: path.read_bytes() for path in (registry, provenance, apk)}
            for occupied in ('both', 'registry', 'provenance', 'dangling'):
                with self.subTest(occupied=occupied):
                    for path in (registry, provenance):
                        path.unlink(missing_ok=True)
                    if occupied in ('both', 'registry'):
                        registry.write_bytes(before[registry])
                        registry.chmod(0o600)
                    if occupied in ('both', 'provenance'):
                        provenance.write_bytes(before[provenance])
                        provenance.chmod(0o600)
                    if occupied == 'dangling':
                        registry.symlink_to(root / 'missing')
                    present = {path: path.read_bytes() for path in (registry, provenance, apk)
                               if path.exists()}
                    with (self.verification_environment(fixture),
                          patch('android_build_snapshot.trusted_build_directory'),
                          patch('android_build_snapshot.trusted_program', side_effect=str),
                          patch('android_build_snapshot.require_exclusive_build_lease'),
                          patch('android_build_snapshot.create_snapshot') as copying):
                        with self.assertRaisesRegex(ValueError, 'fresh OUT_DIR'):
                            run_build(fixture.site, output, root, ['compiler'])
                    copying.assert_not_called()
                    for path, value in present.items():
                        self.assertEqual(path.read_bytes(), value)
                    self.assertTrue(fixture.job.is_dir())
                    if occupied in ('both', 'provenance'):
                        self.assertEqual(record_snapshot(fixture.site, output, fixture.job, fixture.identities),
                                         json.loads(before[registry]))
                    else:
                        with self.assertRaisesRegex(ValueError, 'fresh OUT_DIR'):
                            record_snapshot(fixture.site, output, fixture.job, fixture.identities)

    def test_unsafe_output_names_and_unadmitted_delivery_stop_before_private_copy(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            fixture = self.private_fixture(root)
            out_root = fixture.site / 'src/out'
            old_output = out_root / 'AegisAndroid'
            old_apk = fixture.job / 'src/out/AegisAndroid/apks/ChromePublic.apk'
            old_apk.parent.mkdir(parents=True)
            old_apk.write_bytes(b'previous retained APK')
            record_snapshot(fixture.site, old_output, fixture.job, fixture.identities)
            delivery = out_root / 'AegisAndroidDelivery-41-1'
            delivery.mkdir(parents=True)
            marker = delivery / '.aegis-build-owner'
            product = fixture.admission['productCommit']
            marker.write_text(f'41\n{product}\n')
            before = {path: path.read_bytes() for path in (
                old_apk, registry_path(fixture.site, old_output, root),
                snapshots.private_provenance_path(fixture.site, old_output), marker)}
            jobs = set(root.glob('android-build-*'))
            aab = ['compiler', '--app-bundle', 'beta']
            invalid = [(name, ['compiler'], {}, 'safe physical direct child') for name in (
                'AegisAndroid..2', '-AegisAndroid', 'Aegis Android', 'AegisAndroid+2', 'A' * 65,
                'AegisAndroidDelivery-42-1', delivery.name)]
            invalid.extend([
                ('AegisAndroidDelivery-42-1', aab, {'GITHUB_RUN_ID': '42'}, 'admitted lifecycle marker'),
                ('AegisAndroid-2', aab, {}, 'admitted lifecycle marker'),
                (delivery.name, aab, {'GITHUB_SHA': 'd' * 40}, 'admitted lifecycle marker'),
                (delivery.name, aab, {'GITHUB_RUN_ATTEMPT': '2'}, 'admitted lifecycle marker'),
                (delivery.name, aab, {'AEGIS_ANDROID_DELIVERY_MARKER': '0'}, 'admitted lifecycle marker'),
                (delivery.name, ['--app-bundle'], {}, 'admitted lifecycle marker'),
                ('nested/AegisAndroid', ['compiler'], {}, 'physical output directly below'),
            ])
            environment = {'AEGIS_ANDROID_DELIVERY_MARKER': '1', 'GITHUB_RUN_ID': '41',
                           'GITHUB_RUN_ATTEMPT': '1', 'GITHUB_SHA': product}
            with (patch('android_build_snapshot.trusted_build_directory'),
                  patch('android_build_snapshot.trusted_program', side_effect=str),
                  patch('android_build_snapshot.require_exclusive_build_lease'),
                  patch('android_build_snapshot.create_snapshot') as copying):
                for name, command, overrides, diagnostic in invalid:
                    with self.subTest(name=name, command=command, overrides=overrides):
                        with patch.dict(os.environ, {**environment, **overrides}), self.assertRaisesRegex(ValueError, diagnostic):
                            run_build(fixture.site, out_root / name, root, command)
                        copying.assert_not_called()
                        self.assertEqual(set(root.glob('android-build-*')), jobs)
                        self.assertEqual({path: path.read_bytes() for path in before}, before)
                with (patch.dict(os.environ, environment), patch('android_build_snapshot.preflight_private_build'),
                      patch('android_build_snapshot.admit_registered_sync', return_value={'productCommit': 'd' * 40}),
                      self.assertRaisesRegex(ValueError, 'admitted product commit')):
                    run_build(fixture.site, delivery, root, aab)
                copying.assert_not_called()
                self.assertEqual(set(root.glob('android-build-*')), jobs)
                self.assertEqual({path: path.read_bytes() for path in before}, before)

    def test_interrupted_publication_is_readable_and_exact_replay_never_replaces_records(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            fixture = self.private_fixture(root)
            output = fixture.site / 'src/out/AegisAndroid'
            registry = registry_path(fixture.site, output, root)
            write_record = snapshots.write_private_record

            def interrupt_registry(path, *args, **kwargs):
                if path == registry:
                    raise OSError('interrupted')
                return write_record(path, *args, **kwargs)

            with patch('android_build_snapshot.write_private_record', side_effect=interrupt_registry):
                with self.assertRaisesRegex(OSError, 'interrupted'):
                    record_snapshot(fixture.site, output, fixture.job, fixture.identities)
            self.assertFalse(registry.exists())
            self.assertEqual(retained_snapshot(fixture.site, output, root)['job'], str(fixture.job))
            with self.assertRaisesRegex(ValueError, 'Restore AEGIS_ANDROID_PRIVATE_BUILD_ROOT'):
                snapshots.private_packaging_required(fixture.site, output, None)
            recovered = record_snapshot(fixture.site, output, fixture.job, fixture.identities)
            self.assertEqual(record_snapshot(fixture.site, output, fixture.job, fixture.identities), recovered)
            with self.assertRaisesRegex(ValueError, 'fresh OUT_DIR'):
                record_snapshot(fixture.site, output, fixture.job, {'sourceHead': 'different'})
            registry.write_bytes(b'{"jobName":"other"}')
            with self.assertRaisesRegex(ValueError, 'differs from the retained job provenance'):
                record_snapshot(fixture.site, output, fixture.job, fixture.identities)
            self.assertEqual(registry.read_bytes(), b'{"jobName":"other"}')
            registry.write_text(json.dumps(recovered))
            second = root / 'android-build-second'
            second.mkdir(mode=0o700)
            second_out = fixture.site / 'src/out/AegisAndroid-2'
            record_snapshot(fixture.site, second_out, second, fixture.identities)
            self.assertEqual(retained_snapshot(fixture.site, output, root)['job'], str(fixture.job))
            self.assertEqual(retained_snapshot(fixture.site, second_out, root)['job'], str(second))
            provenance = snapshots.private_provenance_path(fixture.site, fixture.site / 'src/out/race')
            provenance.write_bytes(b'previous provenance')
            provenance.chmod(0o600)
            with self.assertRaises(FileExistsError):
                snapshots.write_private_provenance(fixture.site, fixture.site / 'src/out/race', {}, replace=False)
            self.assertEqual(provenance.read_bytes(), b'previous provenance')

    def test_private_identity_revalidates_live_source_seal_profile_product_and_payloads(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            fixture = self.private_fixture(root)
            fixture.identities.update(platform='android', patchDirectory='patches-android')
            output = fixture.site / 'src/out/AegisAndroid'
            with self.verification_environment(fixture), patch('android_build_snapshot.check_site_lock'):
                verified = verify_private_inputs(fixture.job, fixture.site, fixture.identities, 'apk')
                snapshots.seal_private_inputs(fixture.job, verified)
                record_snapshot(fixture.site, output, fixture.job, verified)
                coordination = snapshots.site_coordination
                def protected_coordination(site, **options):
                    return coordination(site, required=options.get('required', False))

                product_tree = 'b' * 40

                with (patch('android_build_snapshot.site_lock_mode', return_value='shared') as lease,
                      patch('android_build_snapshot.site_coordination', side_effect=protected_coordination) as protected,
                      patch('android_build_snapshot.verify_snapshot_source', return_value=fixture.identities) as source):
                    # Replace the donor through the same stable site/lock view.
                    donor = fixture.site / 'src'
                    donor.rename(fixture.site / 'src.next')
                    shutil.copytree(fixture.site / 'src.next', donor)
                    (fixture.site / '.aegis-android-sync-architecture').write_text('new sync receipt')
                    with (patch('android_build_snapshot.product_git', side_effect=lambda driver, *args:
                                product_tree if args[-1].endswith('^{tree}') else driver['git']()),
                          patch('android_build_snapshot.admit_registered_sync') as admit):
                        identity = snapshots.resolve_private_identity(fixture.site, output, root)
                    admit.assert_not_called()
                    protected.assert_any_call(fixture.site, required=True, protected=True)
                    source.assert_called_once_with(fixture.job, descriptor=8, retained_site=fixture.site)
                    self.assertEqual(lease.call_count, 3)
                    with self.assertRaisesRegex(ValueError, 'Registered source was replaced'):
                        snapshots.check_snapshot_lease(fixture.job, fixture.job / 'src', 8)
                    self.assertEqual(identity['source'], str(fixture.job / 'src'))
                    self.assertEqual(identity['output'], str(fixture.job / 'src/out/AegisAndroid'))
                    self.assertEqual(identity['productTree'], product_tree)
                    self.assertEqual(identity['profile'], 'apk')
                    with self.assertRaisesRegex(ValueError, 'physical direct child'):
                        snapshots.resolve_private_identity(fixture.site, output.parent / 'nested' / output.name, root)
                    source.return_value = {**fixture.identities, 'sourceHead': '0' * 40}
                    with self.assertRaisesRegex(ValueError, 'sealed source'):
                        snapshots.resolve_private_identity(fixture.site, output, root)
                    source.return_value = fixture.identities
                    fixture.driver['git'].return_value = '0' * 40
                    with self.assertRaisesRegex(ValueError, 'product or site'):
                        snapshots.resolve_private_identity(fixture.site, output, root)
                    fixture.driver['git'].return_value = fixture.admission['productCommit']
                    (fixture.job / 'src/buildtools/linux64/gn').write_bytes(b'tampered')
                    with self.assertRaisesRegex(ValueError, 'CIPD payload'):
                        snapshots.resolve_private_identity(fixture.site, output, root)
                path = registry_path(fixture.site, output, root)
                record = json.loads(path.read_bytes())
                record['verified']['profile'] = 'aab'
                path.write_text(json.dumps(record))
                with (patch('android_build_snapshot.site_lock_mode'),
                      patch('android_build_snapshot.site_coordination', side_effect=protected_coordination),
                      self.assertRaisesRegex(ValueError, 'retained job provenance')):
                    snapshots.resolve_private_identity(fixture.site, output, root)
                context = snapshots.read_private_context(fixture.job)
                context.update(buildInputs=record['verified'],
                               buildInputsSha256=snapshots.receipt_digest(record['verified']))
                (fixture.job / 'origin.json').write_text(json.dumps(context))
                provenance = snapshots.private_provenance_path(fixture.site, output)
                proof = json.loads(provenance.read_bytes())
                snapshots.write_private_provenance(fixture.site, output, {**proof, 'publication': record})
                with (patch('android_build_snapshot.site_lock_mode'),
                      patch('android_build_snapshot.site_coordination', side_effect=protected_coordination),
                      self.assertRaisesRegex(ValueError, 'another profile')):
                    snapshots.resolve_private_identity(fixture.site, output, root)

    def test_real_node_private_selectors_reject_lost_fd_and_runtime_bypasses(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            source, output = root / 'src', root / 'src/out/AegisAndroid'
            output.mkdir(parents=True)
            source.chmod(0o700)
            artifact = root / 'staged.apk'
            artifact.write_bytes(b'synthetic APK')
            script = Path(__file__).resolve().parents[1] / 'write-build-identity.mjs'
            command = ['node', str(script), '--phase', 'snapshot', '--out-dir', str(output),
                       '--output', str(root / 'identity.json'), '--artifact', str(artifact),
                       '--artifact-root', str(root), '--android-site', str(root),
                       '--android-output', str(output), '--android-private-root', str(root)]
            env = {**os.environ, 'CHROMIUM_SRC': str(source), 'AEGIS_IDENTITY_TARGET': 'android'}
            for suffix, expected in (([], 'private Android identity failed'),
                                     (['--allow-dirty'], 'no dirty override'),
                                     (['--sourceVerified'], 'unknown argument'),
                                     (['--phase', 'begin'], 'snapshot only')):
                result = subprocess.run(command + suffix, env=env, capture_output=True, text=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(expected, result.stderr)
                self.assertFalse((root / 'identity.json').exists())

    def test_private_retirement_checks_ownership_and_retries_interruption(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            site, storage = root / 'site', root / 'private'
            site.mkdir()
            (site / ('.aegis-producer-site-' + 'a' * 32)).mkdir()
            storage.mkdir(mode=0o700)
            job = storage / 'android-build-fixture'
            job.mkdir(mode=0o700)
            output = site / 'src/out/AegisAndroidDelivery-41-1'
            private_out = job / 'src/out' / output.name
            private_out.mkdir(parents=True)
            (private_out / '.aegis-build-owner').write_text('41\n' + 'a' * 40 + '\n')
            record_snapshot(site, output, job, {'productCommit': 'a' * 40})
            record = registry_path(site, output, storage)
            with self.assertRaisesRegex(ValueError, 'producer marker'):
                retire_snapshot(site, output, storage, '42', 'b' * 40, None)
            self.assertTrue(job.exists())
            self.assertTrue(record.exists())
            # The authoritative publication can be retired even if the
            # process stopped before publishing its auxiliary registry.
            record.unlink()
            with patch('android_build_snapshot.shutil.rmtree', side_effect=OSError('interrupted cleanup')):
                with self.assertRaisesRegex(OSError, 'interrupted cleanup'):
                    retire_snapshot(site, output, storage, '41', 'a' * 40, None)
            self.assertFalse(record.exists())
            self.assertTrue(record.with_suffix('.retiring.json').exists())
            with self.assertRaisesRegex(ValueError, 'being retired'):
                retained_snapshot(site, output, storage)
            retire_snapshot(site, output, storage, '41', 'a' * 40, None)
            retire_snapshot(site, output, storage, '41', 'a' * 40, None)
            self.assertEqual(list(storage.iterdir()), list(storage.glob('.aegis-private-volume-*')))
            self.assertEqual(len(list(storage.iterdir())), 1)

    def publish_snapshot_fixture(self, root, *, profile='apk', bound=True, product_commit='c' * 40):
        storage = root / 'private'
        storage.mkdir(mode=0o700)
        fixture = self.private_fixture(root, profile=profile, storage=storage, product_commit=product_commit)
        fixture.storage = storage
        fixture.output = fixture.site / 'src/out/AegisAndroid'
        fixture.identities.update(platform='android', patchDirectory='patches-android')
        if bound:
            fixture.origin['privateStorage'] = snapshots.create_storage_binding(fixture.job, (fixture.job / 'src').stat())
            (fixture.job / 'origin.json').write_text(json.dumps(fixture.origin))
        (fixture.job / 'src/out' / fixture.output.name).mkdir(parents=True)
        with self.verification_environment(fixture):
            fixture.inputs = verify_private_inputs(fixture.job, fixture.site, fixture.identities, profile)
            snapshots.seal_private_inputs(fixture.job, fixture.inputs)
            record_snapshot(fixture.site, fixture.output, fixture.job, fixture.inputs)
        return fixture

    def synthetic_protected_coordination(self):
        original = snapshots.site_coordination
        return patch('android_build_snapshot.site_coordination',
                     side_effect=lambda site, **options: original(site, required=options.get('required', False)))

    def simulate_compilation_device(self, fixture, device, *, gcs_device=None):
        # Reproduce historical sealed receipts on the current volume. The
        # dependency verifier still returns the current physical source tuple.
        inputs = fixture.inputs
        inputs['privateSourceDevice'] = device
        gcs = inputs['gcsReceipt']
        gcs['privateSourceDevice'] = device if gcs_device is None else gcs_device
        gcs['verifiedGcsSha256'] = snapshots.receipt_digest(
            {name: value for name, value in gcs.items() if name != 'verifiedGcsSha256'})
        inputs['verifiedGcsSha256'] = gcs['verifiedGcsSha256']
        origin = snapshots.read_private_context(fixture.job)
        origin.update(privateSourceDevice=device, buildInputs=inputs,
                      buildInputsSha256=snapshots.receipt_digest(inputs))
        (fixture.job / 'origin.json').write_text(json.dumps(origin))
        proof = snapshots.private_retirement_preflight(fixture.site, fixture.output, fixture.storage)
        proof['publication']['verified'] = inputs
        snapshots.write_private_provenance(fixture.site, fixture.output, proof)
        snapshots.write_private_record(registry_path(fixture.site, fixture.output, fixture.storage),
                                       proof['publication'], replace=True)

    def test_retained_remount_uses_historical_seals_and_live_dependency_tuple(self):
        with tempfile.TemporaryDirectory() as directory, self.synthetic_protected_coordination():
            fixture = self.publish_snapshot_fixture(Path(directory).resolve())
            arguments = fixture.site, fixture.output, fixture.storage
            current = fixture.dependency['privateSourceDevice']
            historical = current + 1
            self.simulate_compilation_device(fixture, historical)
            registry_path(*arguments).unlink()
            self.assertEqual(retained_snapshot(*arguments)['verified'], fixture.inputs)

            with (self.verification_environment(fixture),
                  patch('android_build_snapshot.check_site_lock'),
                  patch('android_build_snapshot.site_lock_mode', return_value='shared'),
                  patch('android_build_snapshot.verify_snapshot_source', return_value=fixture.identities),
                  patch('android_build_snapshot.payload_digest', wraps=payload_digest) as digest):
                source = str(fixture.job / 'src')
                output = str(fixture.job / 'src/out' / fixture.output.name)
                self.assertEqual(snapshots.resolve_snapshot_paths(*arguments, 'paths'), f'{source}\n{output}')
                digest.assert_not_called()
                identity = snapshots.resolve_private_identity(*arguments)
                self.assertEqual((identity['source'], identity['output']), (source, output))
                expected_reads = [call(fixture.job, [destination]) for destination in fixture.gcs['payloads']]
                expected_reads.append(call(fixture.job, fixture.required))
                self.assertCountEqual(digest.call_args_list, expected_reads)

                compiler = fixture.job / 'src/compiler-rust/binary'
                original = compiler.read_bytes()
                compiler.write_bytes(b'changed synthetic compiler')
                digest.reset_mock()
                self.assertEqual(snapshots.resolve_snapshot_paths(*arguments, 'paths'), f'{source}\n{output}')
                digest.assert_not_called()
                with self.assertRaisesRegex(ValueError, 'Private GCS payload differs'):
                    snapshots.resolve_private_identity(*arguments)
                compiler.write_bytes(original)

                with self.assertRaisesRegex(ValueError, 'Private source was replaced'):
                    snapshots.check_snapshot_lease(fixture.job, fixture.job / 'src', 8)
                fixture.dependency['privateSourceDevice'] = historical
                with self.assertRaisesRegex(ValueError, 'admitted privateSourceDevice'):
                    snapshots.resolve_private_identity(*arguments)

            self.simulate_compilation_device(fixture, historical, gcs_device=current)
            with self.assertRaisesRegex(ValueError, 'admitted privateSourceDevice'):
                retained_snapshot(*arguments)
            with (patch('android_build_snapshot.check_site_lock'),
                  self.assertRaisesRegex(ValueError, 'admitted privateSourceDevice')):
                snapshots.resolve_snapshot_paths(*arguments, 'paths')

    def test_retained_apk_uses_current_leased_site_when_historical_path_is_absent(self):
        import fcntl

        with tempfile.TemporaryDirectory() as directory, self.synthetic_protected_coordination():
            root = Path(directory).resolve()
            fixture = self.publish_snapshot_fixture(root)
            context = (fixture.job / 'origin.json').read_bytes()
            historical = fixture.site
            site = historical.rename(root / 'current-view')
            output = site / fixture.output.relative_to(historical)
            verify = Mock(return_value=fixture.identities)

            def inspect_lease(path, descriptor):
                self.assertEqual(path, site)
                snapshots.check_site_lock(path, descriptor)
                if not held:
                    raise ValueError('no verifiable flock')
                return 'shared'

            with (self.verification_environment(fixture), (site / '.aegis-cipd.lock').open('rb') as lease,
                  patch('android_build_snapshot.site_lock_mode', side_effect=inspect_lease),
                  patch('android_build_snapshot.runpy.run_path', return_value={'verify_source': verify})):
                held = True
                fcntl.flock(lease, fcntl.LOCK_SH)
                args = site, output, fixture.storage
                paths = snapshots.resolve_snapshot_paths(*args, 'paths', descriptor=lease.fileno())
                identity = snapshots.resolve_private_identity(*args, descriptor=lease.fileno())
                self.assertEqual(identity['source'], str(fixture.job / 'src'))
                self.assertEqual(identity['output'], str(fixture.job / 'src/out' / output.name))
                self.assertEqual(paths, '\n'.join((identity['source'], identity['output'])))
                self.assertNotIn('private_context', verify.call_args.kwargs)
                fixture.driver['admit_android_sync'].assert_not_called()
                self.assertEqual(snapshots.read_private_record(registry_path(*args))['site'], str(historical))
                self.assertEqual((fixture.job / 'origin.json').read_bytes(), context)
                self.assertFalse(historical.exists())

                other = root / 'other-site'
                other_coordination = other / ('.aegis-producer-site-' + 'b' * 32)
                other_coordination.mkdir(parents=True)
                other_output = other / 'src/out' / output.name
                proof = snapshots.read_private_record(snapshots.private_provenance_path(site, output))
                snapshots.write_private_record(snapshots.private_provenance_path(other, other_output), proof)
                with self.assertRaisesRegex(ValueError, 'another site'):
                    retained_snapshot(other, other_output, fixture.storage, descriptor=lease.fileno())
                with (other / 'other.lock').open('w+b') as wrong_lock:
                    fcntl.flock(wrong_lock, fcntl.LOCK_SH)
                    with self.assertRaisesRegex(ValueError, 'site lock changed'):
                        snapshots.resolve_private_identity(*args, descriptor=wrong_lock.fileno())

                marker = fixture.storage / snapshots.storage_marker(fixture.inputs['privateStorage'])
                saved = marker.rename(fixture.storage / 'saved-marker')
                with self.assertRaisesRegex(ValueError, 'storage binding'):
                    snapshots.resolve_private_identity(*args, descriptor=lease.fileno())
                saved.rename(marker)

                fcntl.flock(lease, fcntl.LOCK_UN)
                held = False
                with self.assertRaisesRegex(ValueError, 'no verifiable flock'):
                    snapshots.resolve_private_identity(*args, descriptor=lease.fileno())
                with self.assertRaisesRegex(ValueError, 'no verifiable flock'):
                    snapshots.resolve_snapshot_paths(*args, 'paths', descriptor=lease.fileno())

    def test_retained_product_tree_uses_scoped_product_git_and_the_sealed_commit(self):
        from candidate import git

        with tempfile.TemporaryDirectory() as directory, self.synthetic_protected_coordination():
            root = Path(directory).resolve()
            product = root / 'product with spaces'
            driver_path = product / 'apps/browser/scripts/ci/android_build_snapshot.py'
            driver_path.parent.mkdir(parents=True)
            driver_path.write_text('Synthetic product input\n')
            snapshot_git(product, 'init', '-q')
            commit = self.cli_commit(product, 'synthetic product identity')
            tree = snapshot_git(product, 'rev-parse', f'{commit}^{{tree}}').decode().strip()
            config = root / 'gitconfig'
            config.write_text(f'[safe]\n\tdirectory = *\n\tdirectory = {product}\n')
            fixture = self.publish_snapshot_fixture(root, product_commit=commit)
            fixture.driver['git'] = Mock(wraps=git)
            source = Mock(return_value=fixture.identities)
            with (self.verification_environment(fixture),
                  patch('android_build_snapshot.__file__', str(driver_path)),
                  patch('android_build_snapshot.site_lock_mode', return_value='shared'),
                  patch('android_build_snapshot.check_site_lock'),
                  patch('android_build_snapshot.verify_snapshot_source', source),
                  patch.dict(os.environ, {'GIT_CONFIG_GLOBAL': str(config), 'GIT_CONFIG_NOSYSTEM': '1'})):
                args = fixture.site, fixture.output, fixture.storage
                self.assertEqual(snapshots.resolve_private_identity(*args)['productTree'], tree)
                queries = [call for call in fixture.driver['git'].call_args_list if call.args[-1].endswith('^{tree}')]
                self.assertEqual(len(queries), 1)
                query = queries[0]
                self.assertEqual(query.args[0], product)
                self.assertEqual(query.args[-1], f'{commit}^{{tree}}')
                self.assertIn('safe.directory=', query.args)
                self.assertIn(f'safe.directory={product}', query.args)
                self.assertNotIn('safe.directory=*', query.args)
                self.assertEqual(query.kwargs['env']['GIT_CONFIG_GLOBAL'], os.devnull)

                def move_product_head(*args, **kwargs):
                    (driver_path.parent / 'new-input').write_text('changed product\n')
                    self.cli_commit(product, 'different product identity')
                    return fixture.identities

                source.side_effect = move_product_head
                with self.assertRaisesRegex(ValueError, 'product commit changed'):
                    snapshots.resolve_private_identity(*args)

    def test_retained_storage_rejects_wrong_marker_source_and_root_on_original_device(self):
        with tempfile.TemporaryDirectory() as directory, self.synthetic_protected_coordination():
            root = Path(directory).resolve()
            fixture = self.publish_snapshot_fixture(root)
            arguments = fixture.site, fixture.output, fixture.storage
            binding = fixture.inputs['privateStorage']
            marker = fixture.storage / snapshots.storage_marker(binding)
            held = marker.rename(fixture.storage / 'held-marker')
            with self.assertRaisesRegex(ValueError, 'binding'):
                retained_snapshot(*arguments)
            marker.mkdir(mode=0o700)
            with self.assertRaisesRegex(ValueError, 'binding'):
                retained_snapshot(*arguments)
            marker.rmdir()
            held.rename(marker)

            source = fixture.job / 'src'
            held = source.rename(fixture.job / 'held-src')
            source.mkdir(mode=0o700)
            with self.assertRaisesRegex(ValueError, 'binding'):
                retained_snapshot(*arguments)
            source.rmdir()
            held.rename(source)

            with (patch('android_build_snapshot.sys.platform', 'linux'),
                  patch('android_build_snapshot.linux_mounts', return_value=[(b'0:1', Path('/'), source)]),
                  self.assertRaisesRegex(ValueError, 'unexpected child mount')):
                snapshots.validate_storage_binding(fixture.job, binding, source.stat().st_ino)

            # Preserve the real job, source and marker inodes on the same
            # device while replacing the root directory at the original path.
            original_root = fixture.storage.rename(root / 'original-private')
            fixture.storage.mkdir(mode=0o700)
            for entry in (fixture.job, marker):
                (original_root / entry.name).rename(entry)
            with self.assertRaisesRegex(ValueError, 'binding'):
                retained_snapshot(*arguments)

    def test_legacy_complete_receipt_requires_original_tuple_and_new_proof_requires_binding(self):
        with tempfile.TemporaryDirectory() as directory, self.synthetic_protected_coordination():
            fixture = self.publish_snapshot_fixture(Path(directory).resolve(), bound=False)
            arguments = fixture.site, fixture.output, fixture.storage
            self.assertEqual(retained_snapshot(*arguments)['verified'], fixture.inputs)
            self.simulate_compilation_device(fixture, fixture.inputs['privateSourceDevice'] + 1)
            with self.assertRaisesRegex(ValueError, 'independent source inode'):
                retained_snapshot(*arguments)
            proof = snapshots.private_retirement_preflight(*arguments)
            snapshots.write_private_provenance(fixture.site, fixture.output, {**proof, 'schemaVersion': 2})
            with self.assertRaisesRegex(ValueError, 'storage binding'):
                retained_snapshot(*arguments)

    def test_bound_retirement_rechecks_marker_after_an_interruption(self):
        with tempfile.TemporaryDirectory() as directory, self.synthetic_protected_coordination():
            fixture = self.publish_snapshot_fixture(Path(directory).resolve())
            arguments = fixture.site, fixture.output, fixture.storage
            product = fixture.admission['productCommit']
            output = fixture.job / 'src/out' / fixture.output.name
            (output / '.aegis-build-owner').write_text(f'41\n{product}\n')
            self.simulate_compilation_device(fixture, fixture.inputs['privateSourceDevice'] + 1)
            with patch('android_build_snapshot.shutil.rmtree', side_effect=OSError('interrupted cleanup')):
                with self.assertRaisesRegex(OSError, 'interrupted cleanup'):
                    retire_snapshot(*arguments, '41', product, None)
            retiring = fixture.storage / ('.' + fixture.job.name + '.retiring')
            marker = fixture.storage / snapshots.storage_marker(fixture.inputs['privateStorage'])
            held = marker.rename(fixture.storage / 'held-marker')
            with self.assertRaisesRegex(ValueError, 'binding'):
                retire_snapshot(*arguments, '41', product, None)
            self.assertTrue(retiring.is_dir())
            held.rename(marker)
            shutil.rmtree(retiring / 'src')  # Simulate an interrupted removal of the renamed tree.
            retire_snapshot(*arguments, '41', product, None)
            retire_snapshot(*arguments, '41', product, None)
            witness, = fixture.storage.glob('.aegis-private-volume-*')
            self.assertEqual(list(fixture.storage.iterdir()), [witness])

    def test_retired_snapshot_retries_on_original_volume_after_site_alias_changes(self):
        from android_cipd import chromium_site_lock

        with tempfile.TemporaryDirectory() as directory, self.synthetic_protected_coordination():
            root = Path(directory).resolve()
            fixture = self.publish_snapshot_fixture(root, profile='aab')
            product = fixture.admission['productCommit']
            (fixture.job / 'src/out' / fixture.output.name / '.aegis-build-owner').write_text(f'41\n{product}\n')
            site = fixture.site.rename(root / 'current-site')
            self.assertFalse(fixture.site.exists())
            output = site / 'src/out' / fixture.output.name
            arguments = site, output, fixture.storage
            binding_marker = fixture.storage / snapshots.storage_marker(fixture.inputs['privateStorage'])
            ticket = registry_path(*arguments).with_suffix('.retiring.json')
            unlink, fsync = os.unlink, os.fsync

            def interrupt_ticket(name, *args, **kwargs):
                if name == ticket.name:
                    raise InterruptedError('before removing private retiring record')
                return unlink(name, *args, **kwargs)

            def interrupt_marker_sync(fd):
                if os.path.samestat(os.fstat(fd), fixture.storage.stat()) and not binding_marker.exists():
                    raise InterruptedError('after removing private binding marker')
                fsync(fd)

            with chromium_site_lock(site, exclusive=True, inspect_git=False) as lease:
                for boundary, operation in ((interrupt_ticket, 'unlink'), (interrupt_marker_sync, 'fsync')):
                    with (self.subTest(boundary=operation), patch.object(os, operation, side_effect=boundary),
                          self.assertRaises(InterruptedError)):
                        retire_snapshot(*arguments, '41', product, lease)
                    proof = snapshots.private_retirement_preflight(*arguments)
                    self.assertTrue(proof['retired'])
                    self.assertFalse(fixture.job.exists())
                    self.assertEqual(ticket.exists(), operation == 'unlink')
                    self.assertEqual(binding_marker.exists(), operation == 'unlink')
                    original = fixture.storage.rename(root / 'original-private')
                    with self.assertRaisesRegex(ValueError, 'Restore the original AEGIS_ANDROID_PRIVATE_BUILD_ROOT'):
                        retire_snapshot(*arguments, '41', product, lease)
                    fixture.storage.mkdir(mode=0o700)
                    with self.assertRaisesRegex(ValueError, 'original private storage volume'):
                        retire_snapshot(*arguments, '41', product, lease)
                    self.assertEqual(list(fixture.storage.iterdir()), [])
                    self.assertEqual((original / ticket.name).exists(), operation == 'unlink')
                    fixture.storage.rmdir()
                    original.rename(fixture.storage)
                self.assertEqual(retire_snapshot(*arguments, '41', product, lease), proof)
                witness, = fixture.storage.glob('.aegis-private-volume-*')
                self.assertEqual(list(fixture.storage.iterdir()), [witness])

    def test_legacy_retired_snapshot_requires_surviving_original_binding(self):
        with tempfile.TemporaryDirectory() as directory, self.synthetic_protected_coordination():
            root = Path(directory).resolve()
            fixture = self.publish_snapshot_fixture(root, profile='aab')
            arguments = fixture.site, fixture.output, fixture.storage
            product = fixture.admission['productCommit']
            proof = snapshots.private_retirement_preflight(*arguments)
            # The previous format persisted the retired flag before removing the job binding.
            shutil.rmtree(fixture.job)
            registry_path(*arguments).unlink()
            snapshots.write_private_provenance(fixture.site, fixture.output, {**proof, 'retired': True})
            marker = fixture.storage / snapshots.storage_marker(fixture.inputs['privateStorage'])
            saved = marker.rename(root / 'saved-binding')
            with self.assertRaisesRegex(ValueError, 'original marker'):
                retire_snapshot(*arguments, '41', product, None)
            self.assertEqual(list(fixture.storage.iterdir()), [])
            saved.rename(marker)
            self.assertTrue(retire_snapshot(*arguments, '41', product, None)['retired'])
            self.assertFalse(marker.exists())
            self.assertTrue(retire_snapshot(*arguments, '41', product, None)['retirement']['storage'])

    def test_registry_only_retirement_retains_the_old_key_across_retry(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            site, storage = root / 'old-site', root / 'private'
            (site / ('.aegis-producer-site-' + 'a' * 32)).mkdir(parents=True)
            storage.mkdir(mode=0o700)
            job = storage / 'android-build-legacy'
            job.mkdir(mode=0o700)
            output = site / 'src/out/AegisAndroidDelivery-41-1'
            private_out = job / 'src/out' / output.name
            private_out.mkdir(parents=True)
            product = 'a' * 40
            (private_out / '.aegis-build-owner').write_text(f'41\n{product}\n')
            registry = registry_path(site, output, storage, legacy=True)
            snapshots.write_private_record(registry, {'site': str(site), 'output': str(output), 'job': str(job),
                                                      'privateOutput': str(private_out), 'verified': {}})
            with (patch.object(shutil, 'rmtree', side_effect=InterruptedError('private removal interrupted')),
                  self.assertRaises(InterruptedError)):
                retire_snapshot(site, output, storage, '41', product, None)
            self.assertTrue(registry.with_suffix('.retiring.json').is_file())
            live_site = site.rename(root / 'current-site')
            live_output = live_site / output.relative_to(site)
            self.assertTrue(retire_snapshot(live_site, live_output, storage, '41', product, None)['retired'])
            witness, = storage.glob('.aegis-private-volume-*')
            self.assertEqual(list(storage.iterdir()), [witness])

    def test_retained_bundletool_stages_only_the_sealed_physical_jar(self):
        with tempfile.TemporaryDirectory() as directory, self.synthetic_protected_coordination():
            root = Path(directory).resolve()
            fixture = self.publish_snapshot_fixture(root, profile='aab')
            arguments = fixture.site, fixture.output, fixture.storage
            self.assertEqual(fixture.inputs['bundletoolSha256'], hashlib.sha256(BUNDLETOOL_BYTES).hexdigest())
            self.assertNotIn('bundletoolSha256', fixture.inputs['cipdReceipt'])
            self.simulate_compilation_device(fixture, fixture.inputs['privateSourceDevice'] + 1)
            with patch('android_build_snapshot.payload_digest', wraps=payload_digest) as digest:
                record = retained_snapshot(*arguments)
            self.assertCountEqual(digest.call_args_list, [
                call(fixture.job, [destination]) for destination in fixture.gcs['payloads']])
            compiler = fixture.job / 'src/compiler-rust/binary'
            original = compiler.read_bytes()
            compiler.write_bytes(b'changed synthetic compiler')
            with self.assertRaisesRegex(ValueError, 'Private GCS payload differs'):
                retained_snapshot(*arguments)
            compiler.write_bytes(original)
            jar = fixture.job / snapshots.BUNDLETOOL_JAR
            destination = root / 'bundletool.jar'
            options = {'site': fixture.site, 'output': fixture.output}
            self.assertEqual(snapshots.stage_retained_bundletool(record, str(destination), **options), destination)
            jar.write_bytes(b'altered inert bundletool')
            self.assertEqual(destination.read_bytes(), BUNDLETOOL_BYTES)
            destination.unlink()
            with self.assertRaisesRegex(ValueError, 'authenticated digest'):
                snapshots.stage_retained_bundletool(record, destination, **options)
            self.assertFalse(destination.exists())

            jar.write_bytes(BUNDLETOOL_BYTES)
            digest_stream = snapshots.stream_digest

            def corrupt_staged_bytes(stream, staged=None, **options):
                digest = digest_stream(stream, staged, **options)
                if staged is not None:
                    staged.seek(0)
                    staged.write(b'!')
                return digest

            with patch('android_build_snapshot.stream_digest', side_effect=corrupt_staged_bytes):
                with self.assertRaisesRegex(ValueError, 'authenticated digest'):
                    snapshots.stage_retained_bundletool(record, destination, **options)
            self.assertFalse(destination.exists())

            jar.unlink()
            outside = root / 'outside.jar'
            outside.write_bytes(BUNDLETOOL_BYTES)
            jar.symlink_to(outside)
            with self.assertRaisesRegex(ValueError, 'physical bundletool'):
                snapshots.stage_retained_bundletool(record, destination, **options)
            jar.unlink()
            os.link(outside, jar)
            with self.assertRaisesRegex(ValueError, 'unshared bundletool'):
                snapshots.stage_retained_bundletool(record, destination, **options)
            for verified in ({}, {**fixture.inputs, 'profile': 'apk'}, {**fixture.inputs, 'bundletoolSha256': None}):
                with self.subTest(profile=verified.get('profile')), self.assertRaisesRegex(ValueError, 'authenticated'):
                    snapshots.stage_retained_bundletool({**record, 'verified': verified}, destination, **options)
            with self.assertRaisesRegex(ValueError, 'protected publication'):
                snapshots.stage_retained_bundletool(
                    {**record, 'verified': {**fixture.inputs, 'bundletoolSha256': '0' * 64}}, destination, **options)
            self.assertFalse(destination.exists())

    def test_retained_aab_stages_bundletool_through_current_site(self):
        import fcntl

        with tempfile.TemporaryDirectory() as directory, self.synthetic_protected_coordination():
            root = Path(directory).resolve()
            fixture = self.publish_snapshot_fixture(root, profile='aab')
            historical = fixture.site
            site = historical.rename(root / 'current-view')
            output = site / fixture.output.relative_to(historical)
            arguments = site, output, fixture.storage
            record = retained_snapshot(*arguments)
            self.assertFalse(historical.exists())
            self.assertEqual(record['site'], str(historical))

            held = False

            def inspect_lease(path, descriptor):
                self.assertEqual(path, site)
                snapshots.check_site_lock(path, descriptor)
                if not held:
                    raise ValueError('Inherited Chromium site descriptor has no verifiable flock')
                return 'shared'

            destination = root / 'bundletool.jar'
            with ((site / '.aegis-cipd.lock').open('rb') as lease,
                  patch.object(snapshots, 'site_lock_mode', side_effect=inspect_lease) as inspect):
                options = {'site': site, 'output': output, 'descriptor': lease.fileno()}
                fcntl.flock(lease, fcntl.LOCK_SH)
                held = True
                self.assertEqual(snapshots.stage_retained_bundletool(record, destination, **options), destination)
                self.assertEqual(destination.read_bytes(), BUNDLETOOL_BYTES)
                destination.unlink()
                inspect.assert_called_once_with(site, lease.fileno())

                proof = snapshots.private_retirement_preflight(*arguments)
                other = root / 'other-site'
                (other / ('.aegis-producer-site-' + 'b' * 32)).mkdir(parents=True)
                other_output = other / 'src/out' / output.name
                snapshots.write_private_record(snapshots.private_provenance_path(other, other_output), proof)
                with self.assertRaisesRegex(ValueError, 'another site or output'):
                    snapshots.stage_retained_bundletool(record, destination, site=other, output=other_output)
                self.assertFalse(destination.exists())

                changed = {**record, 'site': str(root / 'different-build-view')}
                with self.assertRaisesRegex(ValueError, 'protected publication'):
                    snapshots.stage_retained_bundletool(changed, destination, **options)
                self.assertFalse(destination.exists())

                registry = registry_path(*arguments)
                snapshots.write_private_record(registry, changed, replace=True)
                with self.assertRaisesRegex(ValueError, 'registry differs'):
                    snapshots.stage_retained_bundletool(record, destination, **options)
                self.assertFalse(destination.exists())
                snapshots.write_private_record(registry, record, replace=True)

                retiring = registry.rename(registry.with_suffix('.retiring.json'))
                with self.assertRaisesRegex(ValueError, 'being retired'):
                    snapshots.stage_retained_bundletool(record, destination, **options)
                self.assertFalse(destination.exists())
                retiring.rename(registry)
                snapshots.write_private_provenance(site, output, {**proof, 'retired': True})
                with self.assertRaisesRegex(ValueError, 'protected publication'):
                    snapshots.stage_retained_bundletool(record, destination, **options)
                self.assertFalse(destination.exists())
                snapshots.write_private_provenance(site, output, proof)

                marker = fixture.storage / snapshots.storage_marker(fixture.inputs['privateStorage'])
                saved = marker.rename(fixture.storage / 'saved-marker')
                with self.assertRaisesRegex(ValueError, 'storage binding'):
                    snapshots.stage_retained_bundletool(record, destination, **options)
                self.assertFalse(destination.exists())
                saved.rename(marker)

                with (other / '.aegis-cipd.lock').open('w+b') as wrong:
                    fcntl.flock(wrong, fcntl.LOCK_SH)
                    with self.assertRaisesRegex(ValueError, 'site lock changed'):
                        snapshots.stage_retained_bundletool(record, destination, site=site, output=output,
                                                            descriptor=wrong.fileno())
                self.assertFalse(destination.exists())
                fcntl.flock(lease, fcntl.LOCK_UN)
                held = False
                with self.assertRaisesRegex(ValueError, 'no verifiable flock'):
                    snapshots.stage_retained_bundletool(record, destination, **options)
                self.assertFalse(destination.exists())

    def test_aab_input_seal_rejects_a_link_in_authenticated_cipd_staging(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            fixture = self.private_fixture(root, profile='aab')
            outside = root / 'outside.jar'
            outside.write_bytes(BUNDLETOOL_BYTES)
            install = fixture.installed.side_effect

            def install_link(*args, **options):
                receipt = install(*args, **options)
                jar = args[-1] / snapshots.BUNDLETOOL_JAR
                jar.unlink()
                jar.symlink_to(outside)
                return receipt

            fixture.installed.side_effect = install_link
            with self.verification_environment(fixture), self.assertRaisesRegex(ValueError, 'physical bundletool'):
                verify_private_inputs(fixture.job, fixture.site, fixture.identities, 'aab')
            self.assertFalse((fixture.job / snapshots.BUNDLETOOL_JAR).exists())

    def test_resolve_paths_uses_one_lookup_and_rejects_line_breaks(self):
        arguments = Path('/site'), Path('/site/src/out/APK'), Path('/private')
        record = {'job': '/private/build', 'privateOutput': '/private/build/src/out/APK'}
        with (patch('android_build_snapshot.check_site_lock') as lease,
              patch('android_build_snapshot.retained_snapshot', return_value=record) as lookup):
            self.assertEqual(snapshots.resolve_snapshot_paths(*arguments, 'paths'),
                             '/private/build/src\n/private/build/src/out/APK')
            lease.assert_called_once_with(arguments[0], 8)
            lookup.assert_called_once_with(*arguments, descriptor=8, verify_gcs_payloads=False)
            for field, character in (('job', '\n'), ('privateOutput', '\r')):
                with self.subTest(field=field), self.assertRaisesRegex(ValueError, 'CR or LF'):
                    lookup.return_value = {**record, field: record[field] + character}
                    snapshots.resolve_snapshot_paths(*arguments, 'paths')

    def test_resolve_paths_rechecks_retained_publication_paths_storage_and_seal(self):
        with (tempfile.TemporaryDirectory() as directory, self.synthetic_protected_coordination(),
              patch('android_build_snapshot.check_site_lock')):
            root = Path(directory).resolve()
            fixture = self.publish_snapshot_fixture(root)
            arguments = fixture.site, fixture.output, fixture.storage
            registry = registry_path(*arguments)
            publication = snapshots.private_provenance_path(*arguments[:2])
            output = fixture.job / 'src/out' / fixture.output.name
            marker = fixture.storage / snapshots.storage_marker(fixture.inputs['privateStorage'])
            origin = fixture.job / 'origin.json'
            for path, diagnostic in ((publication, 'live retained provenance'), (marker, 'storage binding')):
                with self.subTest(path=path):
                    saved = path.rename(path.with_suffix('.saved'))
                    with self.assertRaisesRegex(ValueError, diagnostic):
                        snapshots.resolve_snapshot_paths(*arguments, 'paths')
                    saved.rename(path)

            alternate = output.rename(output.with_name('alternate-output'))
            output.symlink_to(alternate)
            with self.assertRaisesRegex(ValueError, 'invalid private output'):
                snapshots.resolve_snapshot_paths(*arguments, 'paths')
            output.unlink()
            alternate.rename(output)

            record = registry.read_bytes()
            registry.write_text(json.dumps({**json.loads(record), 'jobName': 'android-build-other'}))
            with self.assertRaisesRegex(ValueError, 'retained job provenance'):
                snapshots.resolve_snapshot_paths(*arguments, 'paths')
            registry.write_bytes(record)

            context = snapshots.read_private_context(fixture.job)
            origin.write_text(json.dumps({**context, 'buildInputsSha256': '0' * 64}))
            with self.assertRaisesRegex(ValueError, 'seal is inconsistent'):
                snapshots.resolve_snapshot_paths(*arguments, 'paths')

    def compiler_fixture(self, job, admission, destinations=None):
        objects = []
        if destinations is None:
            destinations = {role: 'src/compiler-' + role for role in ('clang', 'clang-runtime', 'rust')}
        for role, destination in {**destinations, **snapshots.NODE_GCS_DESTINATIONS}.items():
            root = job / destination
            root.mkdir(parents=True, exist_ok=True)
            (root / 'binary').write_bytes(role.encode())
            bucket = 'chromium-nodejs' if role in snapshots.NODE_GCS_DESTINATIONS else 'fixture'
            objects.append({'destination': destination, 'bucket': bucket, 'objectName': role + '.tar',
                            'generation': 1, 'size': 1, 'sha256': 'a' * 64, 'role': role})
        sysroot = job / HOST_SYSROOT['destination']
        sysroot.mkdir(parents=True, exist_ok=True)
        (sysroot / 'fixture-header.h').write_bytes(b'host sysroot fixture')
        objects.append(dict(HOST_SYSROOT))
        admission['gcsObjects'] = objects
        private = (job / 'src').stat()
        defaults = {'productCommit': 'c' * 40, 'siteId': 'a' * 32, 'donorHead': 'e' * 40,
                    'donorV8Head': 'f' * 40, 'sourceDevice': private.st_dev, 'sourceInode': private.st_ino + 1,
                    'syncReceiptSha256': 'e' * 64, 'gclientSha256': 'd' * 64,
                    'gclientArgsSha256': hashlib.sha256(GCLIENT_ARGS_BYTES).hexdigest(), 'gitDependencies': {}}
        for name, value in defaults.items():
            admission.setdefault(name, value)
        receipt = {**snapshots.receipt_admission_binding(admission),
                   **dict.fromkeys(('sourceHead', 'chromiumTree', 'v8Tree'), 'a' * 40),
                   'privateSourceDevice': private.st_dev, 'privateSourceInode': private.st_ino,
                   'schemaVersion': 1, 'chromiumBase': admission['chromiumBase'],
                   'syncConfigSha256': admission['syncConfigSha256'], 'profile': 'apk', 'objects': objects,
                   'payloads': {row['destination']: payload_digest(job, [row['destination']]) for row in objects}}
        receipt['verifiedGcsSha256'] = hashlib.sha256(
            json.dumps(receipt, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        return receipt

    def _build_registered_fixture(self, root, *, product_commit='c' * 40):
        site = root / 'registered'
        (site / 'src/v8').mkdir(parents=True)
        (site / ('.aegis-producer-site-' + 'a' * 32)).mkdir()
        (site / '.aegis-cipd.lock').touch()
        for repository in (site / 'src', site / 'src/v8'):
            snapshot_git(repository, 'init', '-q')
            (repository / 'BUILD.gn').write_text('verified source')
            snapshot_git(repository, 'add', 'BUILD.gn')
            snapshot_git(repository, '-c', 'gc.auto=0', '-c', 'user.name=Fixture', '-c', 'user.email=test@example.invalid',
                         '-c', 'commit.gpgSign=false', 'commit', '-qm', 'fixture')
        v8_head = snapshot_git(site / 'src/v8', 'rev-parse', 'HEAD').decode().strip()
        snapshot_git(site / 'src', 'update-index', '--add', '--cacheinfo', f'160000,{v8_head},v8')
        ignored = ('/out/', '/buildtools/', '/third_party/', '/compiler-*/', HOST_SYSROOT['destination'][3:] + '/', *(
            '/' + name.removeprefix('src/') for name in sorted(snapshots.REQUIRED_GENERATED_FILES)))
        (site / 'src/.gitignore').write_text('\n'.join(ignored) + '\n')
        snapshot_git(site / 'src', 'add', '.gitignore')
        snapshot_git(site / 'src', '-c', 'gc.auto=0', '-c', 'user.name=Fixture', '-c', 'user.email=test@example.invalid',
                     'commit', '--no-gpg-sign', '-qm', 'V8 gitlink')
        (site / '.gclient').write_text("target_os = ['android']\n")
        (site / '.aegis-android-sync-architecture').write_text('{"fixture":true}\n')
        generated = write_generated_files(site)
        source = (site / 'src').stat()
        admission = {'schemaVersion': 1, 'productCommit': product_commit, 'siteId': 'a' * 32,
                     'chromiumBase': snapshot_git(site / 'src', 'rev-parse', 'HEAD').decode().strip(),
                     'donorHead': snapshot_git(site / 'src', 'rev-parse', 'HEAD').decode().strip(),
                     'donorV8Head': snapshot_git(site / 'src/v8', 'rev-parse', 'HEAD').decode().strip(),
                     'sourceDevice': source.st_dev, 'sourceInode': source.st_ino,
                     'syncHostCpu': 'x64', 'syncConfigSha256': 'b' * 64,
                     'gclientSha256': hashlib.sha256((site / '.gclient').read_bytes()).hexdigest(),
                     'gclientArgsSha256': generated[GCLIENT_ARGS], 'generatedFiles': generated,
                     'syncReceiptSha256': hashlib.sha256((site / '.aegis-android-sync-architecture').read_bytes()).hexdigest()}
        self.compiler_fixture(site, admission)
        return site, admission

    def registered_fixture(self, root, *, product_commit='c' * 40):
        cls = type(self)
        if cls._registered_template is None:
            template_root = cls._fixture_cache_root / 'registered-base'
            template_root.mkdir(mode=0o700)
            cls._registered_template = self._build_registered_fixture(template_root)
        template_site, template_admission = cls._registered_template
        site = root / 'registered'
        shutil.copytree(template_site, site, symlinks=True)
        source = (site / 'src').stat()
        admission = copy.deepcopy(template_admission)
        admission.update(productCommit=product_commit, sourceDevice=source.st_dev, sourceInode=source.st_ino)
        return site, admission

    def private_fixture(self, root, *, profile='apk', storage=None, product_commit='c' * 40):
        cls = type(self)
        if profile not in cls._private_templates:
            template_root = cls._fixture_cache_root / f'private-{profile}'
            template_root.mkdir(mode=0o700)
            template_site, template_admission = self.registered_fixture(template_root)
            template_job = template_root / 'android-build-fixture'
            template_job.mkdir(mode=0o700)
            copy_source(template_site / 'src', template_job / 'src',
                        dependencies={Path('v8'): template_admission['donorV8Head']})
            write_generated_files(template_job)
            shutil.copyfile(template_site / '.gclient', template_job / '.gclient')
            template_identities = {'chromiumBase': template_admission['chromiumBase'],
                                   **snapshots.source_identity(template_job)}
            template_gcs = self.compiler_fixture(template_job, copy.deepcopy(template_admission))
            cls._private_templates[profile] = (template_site, template_admission, template_job,
                                               template_identities, template_gcs)
        template_site, template_admission, template_job, template_identities, template_gcs = cls._private_templates[profile]
        site = root / 'registered'
        shutil.copytree(template_site, site, symlinks=True)
        job = (storage or root) / 'android-build-fixture'
        shutil.copytree(template_job, job, symlinks=True)
        job.chmod(0o700)
        source = (site / 'src').stat()
        private = (job / 'src').stat()
        admission = copy.deepcopy(template_admission)
        admission.update(productCommit=product_commit, sourceDevice=source.st_dev, sourceInode=source.st_ino)
        origin = {'site': str(site), 'sourceDevice': admission['sourceDevice'],
                  'sourceInode': admission['sourceInode'], 'donorHead': admission['donorHead'],
                  'privateSourceDevice': private.st_dev, 'privateSourceInode': private.st_ino,
                  'syncAdmission': admission, 'buildProfile': profile}
        context = job / 'origin.json'
        context.write_text(json.dumps(origin))
        context.chmod(0o600)
        identities = dict(template_identities)
        binding = {**snapshots.receipt_admission_binding(admission), **identities,
                   'privateSourceDevice': private.st_dev, 'privateSourceInode': private.st_ino, 'schemaVersion': 1}
        dependency = {**binding, 'gitDependenciesSha256': snapshots.receipt_digest(admission['gitDependencies'])}
        gcs = copy.deepcopy(template_gcs)
        gcs.update(binding, profile=profile)
        gcs['verifiedGcsSha256'] = snapshots.receipt_digest({k: v for k, v in gcs.items() if k != 'verifiedGcsSha256'})
        driver = {'git': Mock(return_value=admission['productCommit']), 'ANDROID_PRIVATE_INPUTS_API': 2,
                  'product_status': Mock(return_value=''), 'admit_android_sync': Mock(return_value=admission),
                  'verify_android_private_deps': Mock(return_value=dependency),
                  'verify_android_private_gcs': Mock(return_value=gcs)}
        required = {'src/buildtools/linux64': [{'package': 'fixture/gn', 'instance_id': 'fixture-instance'}]}
        if profile == 'aab':
            required[snapshots.BUNDLETOOLS] = [{'package': 'fixture/bundletool', 'instance_id': 'fixture-bundletool'}]
        packages = [{'directory': directory, 'package': pin['package'], 'instance': pin['instance_id'], 'files': 1}
                    for directory, pins in required.items() for pin in pins]
        inventory = {'receiptKind': 'tool-inventory', 'chromiumCommit': admission['chromiumBase'],
                     'sourceHead': admission['donorHead'], 'profile': profile, 'packages': packages,
                     'verifiedCipdSha256': snapshots.receipt_digest(packages)}

        def installed_tools(*args, reserve):
            tool = args[-1] / 'src/buildtools/linux64'
            tool.mkdir(parents=True)
            (tool / 'gn').write_bytes(b'authenticated tool')
            if profile == 'aab':
                jar = args[-1] / snapshots.BUNDLETOOL_JAR
                jar.parent.mkdir(parents=True)
                jar.write_bytes(BUNDLETOOL_BYTES)
                jar.chmod(0o600)
            return inventory

        return SimpleNamespace(site=site, admission=admission, job=job, origin=origin, identities=identities,
                               dependency=dependency, gcs=gcs, driver=driver, required=required,
                               inventory=inventory, installed=Mock(side_effect=installed_tools))

    def verification_environment(self, fixture):
        stack = ExitStack()
        stack.enter_context(patch('android_build_snapshot.preflight_private_build', return_value=fixture.driver))
        stack.enter_context(patch('android_build_snapshot.require_product_verifier', return_value=fixture.driver))
        stack.enter_context(patch('android_build_snapshot.private_cipd_client', return_value=sys.executable))
        stack.enter_context(patch('android_build_snapshot.trusted_program', side_effect=str))
        stack.enter_context(patch('android_build_snapshot.admit_registered_sync', return_value=fixture.admission))
        stack.enter_context(patch('android_build_snapshot.read_package_pins', return_value={}))
        stack.enter_context(patch('android_build_snapshot.required_packages', return_value=fixture.required))
        stack.enter_context(patch('android_build_snapshot.verify_installation', fixture.installed))
        return stack

    def delivery_module(self):
        path = Path(__file__).resolve().parents[4] / 'scripts/release/android-delivery.py'
        spec = importlib.util.spec_from_file_location('pr486_delivery_fixture', path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_malformed_admission_stops_before_private_copy(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            site, valid = self.registered_fixture(root)
            parent = root / 'private'
            parent.mkdir(mode=0o700)
            driver = {'git': Mock(return_value=valid['productCommit'])}
            cases = [(name, None) for name in valid]
            cases += [('schemaVersion', True), ('schemaVersion', 1.0), ('sourceDevice', True),
                      ('sourceInode', True), ('sourceInode', valid['sourceInode'] + 1),
                      ('productCommit', 'f' * 40), ('donorHead', 'f' * 40), ('donorV8Head', 'f' * 40),
                      ('syncHostCpu', 'arm64'), ('siteId', 'f' * 32), ('gclientSha256', ['a' * 64]),
                      ('gclientArgsSha256', 'bad digest')]
            cases += [('generatedFiles', {k: v for k, v in valid['generatedFiles'].items() if k != LASTCHANGE}),
                      ('generatedFiles', {k: v for k, v in valid['generatedFiles'].items() if k != DAWN_VERSION}),
                      ('generatedFiles', {**valid['generatedFiles'], 'src/__pycache__/extra.pyc': 'a' * 64}),
                      ('generatedFiles', {**valid['generatedFiles'], GCLIENT_ARGS: 'b' * 64}),
                      ('gitDependencies', {'src/third_party/../unselected': 'a' * 40}),
                      ('gitDependencies', {'src/v8': 'a' * 40}),
                      ('gitDependencies', {'src/third_party/dependency': 'not-a-commit'})]
            for role in snapshots.NODE_GCS_DESTINATIONS:
                cases.append(('gcsObjects', [obj for obj in valid['gcsObjects'] if obj['role'] != role]))
            for field, value in (('destination', 'src/../outside'), ('destination', 'src//compiler'),
                                 ('generation', True), ('size', 0), ('sha256', []), ('role', []),
                                 ('objectName', '../compiler.tar'), ('bucket', 'invalid bucket')):
                objects = copy.deepcopy(valid['gcsObjects'])
                objects[0][field] = value
                cases.append(('gcsObjects', objects))
            for name, value in cases:
                admission = copy.deepcopy(valid)
                admission[name] = value
                with (self.subTest(field=name, value=value),
                      patch('android_build_snapshot.preflight_private_build', return_value=driver),
                      patch('android_build_snapshot.copy_source') as copying,
                      patch('android_build_snapshot.tempfile.mkdtemp') as allocating):
                    with self.assertRaises(ValueError):
                        create_snapshot(site, parent, minimum_free_gib=0, admission=admission)
                    copying.assert_not_called()
                    allocating.assert_not_called()
            with (patch('android_build_snapshot.preflight_private_build', return_value=driver),
                  self.assertRaisesRegex(ValueError, 'sync admission')):
                create_snapshot(site, parent, minimum_free_gib=0)
            self.assertEqual(list(parent.iterdir()), [])

    def test_snapshot_rejects_an_admission_the_provider_did_not_authenticate(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            site, admission = self.registered_fixture(root)
            parent = root / 'private'
            parent.mkdir(mode=0o700)
            different = {**admission, 'syncConfigSha256': 'f' * 64}
            driver = {'git': Mock(return_value=admission['productCommit'])}
            with (patch('android_build_snapshot.preflight_private_build', return_value=driver),
                  patch('android_build_snapshot.admit_registered_sync', return_value=different),
                  patch('android_build_snapshot.tempfile.mkdtemp') as allocating,
                  patch('android_build_snapshot.copy_source') as copying):
                with self.assertRaisesRegex(ValueError, 'provider-authenticated'):
                    create_snapshot(site, parent, admission=admission, minimum_free_gib=0)
                allocating.assert_not_called()
                copying.assert_not_called()

    def test_delivery_rejects_malformed_admission_before_spool(self):
        delivery = self.delivery_module()
        with tempfile.TemporaryDirectory() as directory:
            site, admission = self.registered_fixture(Path(directory).resolve())
            for rejected in (None, {}, {**admission, 'schemaVersion': True}):
                driver = {'git': Mock(return_value=admission['productCommit']),
                          'admit_android_sync': Mock(return_value=rejected)}
                with (self.subTest(admission=rejected),
                      patch.object(delivery.build_snapshots, 'preflight_private_build', return_value=driver),
                      patch.object(delivery, 'producer_spool') as spool,
                      patch.object(delivery.signer_inputs, 'open_new_spool') as opening,
                      (site / '.aegis-cipd.lock').open('rb') as lease):
                    with self.assertRaisesRegex(ValueError, 'sync admission'):
                        delivery.compile_locked_bundle({}, {'source': {}, 'runId': '41'},
                                                       site, site / 'src/out/delivery', lease.fileno())
                    spool.assert_not_called()
                    opening.assert_not_called()
                    self.assertFalse((site / 'src/out').exists())

    def test_formal_copy_and_delivery_require_protected_coordination_before_allocation(self):
        delivery = self.delivery_module()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            site, admission = self.registered_fixture(root)
            parent = root / 'private'
            parent.mkdir(mode=0o700)
            driver = {'git': Mock(return_value=admission['productCommit']),
                      'admit_android_sync': Mock(return_value=admission)}
            with (patch('android_build_snapshot.preflight_private_build', return_value=driver),
                  patch.object(delivery.build_snapshots, 'preflight_private_build', return_value=driver),
                  patch('android_build_snapshot.copy_source') as copying,
                  patch('android_build_snapshot.tempfile.mkdtemp') as allocating,
                  patch.object(delivery, 'producer_spool') as spool,
                  patch.object(delivery.signer_inputs, 'open_new_spool') as opening,
                  (site / '.aegis-cipd.lock').open('rb') as lease):
                with self.assertRaisesRegex(ValueError, 'protected split-account'):
                    create_snapshot(site, parent, admission=admission, descriptor=lease.fileno())
                with self.assertRaisesRegex(ValueError, 'protected split-account'):
                    delivery.compile_locked_bundle({}, {'source': {}, 'runId': '41'},
                                                   site, site / 'src/out/delivery', lease.fileno())
                copying.assert_not_called()
                allocating.assert_not_called()
                spool.assert_not_called()
                opening.assert_not_called()
                self.assertEqual(list(parent.iterdir()), [])
                self.assertFalse((site / 'src/out').exists())

    def test_old_provider_stops_before_snapshot_or_delivery_spool(self):
        delivery = self.delivery_module()
        methods = {'git': Mock(), 'admit_android_sync': Mock(), 'verify_android_private_deps': Mock(),
                   'verify_android_private_gcs': Mock()}
        providers = [{}, {**methods, 'ANDROID_PRIVATE_INPUTS_API': 0},
                     {**methods, 'ANDROID_PRIVATE_INPUTS_API': 1},
                     {**methods, 'ANDROID_PRIVATE_INPUTS_API': True},
                     {**methods, 'ANDROID_PRIVATE_INPUTS_API': 2.0},
                     {**methods, 'ANDROID_PRIVATE_INPUTS_API': 2, 'verify_android_private_gcs': None}]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            site, parent = root / 'site', root / 'private'
            site.mkdir()
            parent.mkdir(mode=0o700)
            output = site / 'src/out/AegisAndroid'
            for provider in providers:
                with (self.subTest(provider=provider.get('ANDROID_PRIVATE_INPUTS_API')),
                      patch('android_build_snapshot.trusted_program', side_effect=str),
                      patch('android_build_snapshot.runpy.run_path', return_value=provider),
                      patch('android_build_snapshot.copy_source') as copying,
                      patch.object(delivery, 'producer_spool') as spool,
                      patch.object(delivery.signer_inputs, 'open_new_spool') as opening):
                    with self.assertRaisesRegex(ValueError, 'versioned recursive'):
                        create_snapshot(site, parent, minimum_free_gib=0)
                    with self.assertRaisesRegex(ValueError, 'versioned recursive'):
                        delivery.compile_locked_bundle({}, {'source': {}, 'runId': '41'}, site, output, None)
                    copying.assert_not_called()
                    spool.assert_not_called()
                    opening.assert_not_called()
                    self.assertFalse(output.parent.exists())
            self.assertEqual(list(parent.iterdir()), [])

    def test_offline_client_stops_before_snapshot_or_delivery_spool(self):
        delivery = self.delivery_module()
        driver = {'ANDROID_PRIVATE_INPUTS_API': 2, 'git': Mock(), 'admit_android_sync': Mock(),
                  'verify_android_private_deps': Mock(), 'verify_android_private_gcs': Mock()}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            site, parent = root / 'site', root / 'private'
            site.mkdir()
            parent.mkdir(mode=0o700)
            client = root / 'not-executable'
            client.write_text('fixture')
            for configured in ('', 'cipd', str(root / 'missing'), str(client), str(root)):
                with (self.subTest(client=configured),
                      patch('android_build_snapshot.runpy.run_path', return_value=driver),
                      patch('android_build_snapshot.trusted_program', side_effect=str),
                      patch.dict(os.environ, {'CUSTOM_CIPD_CLIENT': configured, 'AEGIS_ANDROID_CIPD_ARCHIVES': '/offline'}),
                      patch('android_build_snapshot.copy_source') as copying,
                      patch.object(delivery, 'producer_spool') as spool):
                    with self.assertRaisesRegex(ValueError, 'CUSTOM_CIPD_CLIENT'):
                        create_snapshot(site, parent, minimum_free_gib=0)
                    with self.assertRaisesRegex(ValueError, 'CUSTOM_CIPD_CLIENT'):
                        delivery.compile_locked_bundle({}, {'source': {}, 'runId': '41'},
                                                       site, site / 'src/out/delivery', None)
                    copying.assert_not_called()
                    spool.assert_not_called()
            self.assertEqual(list(parent.iterdir()), [])

    def test_dependency_receipt_requires_every_product_source_and_sync_binding(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = self.private_fixture(Path(directory).resolve())
            original = copy.deepcopy(fixture.dependency)
            fields = (*snapshots.ADMISSION_BINDINGS, 'syncAdmissionSha256', 'schemaVersion', 'privateSourceDevice',
                      'privateSourceInode', 'sourceHead', 'chromiumTree', 'v8Tree', 'gitDependenciesSha256')
            with self.verification_environment(fixture):
                for name in fields:
                    for value in (None, True, [], 'wrong'):
                        fixture.driver['verify_android_private_deps'].return_value = {**original, name: value}
                        with self.subTest(field=name, value=value):
                            with self.assertRaises(ValueError):
                                verify_private_inputs(fixture.job, fixture.site, fixture.identities, 'apk')
                            self.assertFalse((fixture.job / 'tools').exists())
                            fixture.installed.assert_not_called()

    def test_gcs_receipt_requires_full_bindings_archive_set_manifest_and_digest(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = self.private_fixture(Path(directory).resolve())
            with (patch('android_build_snapshot.payload_digest') as digest,
                  self.assertRaisesRegex(ValueError, 'GCS receipt digest')):
                validate_gcs_receipt({**fixture.gcs, 'verifiedGcsSha256': '0' * 64}, fixture.admission,
                                     'apk', fixture.job, verified=fixture.identities, verify_payloads=False)
            digest.assert_not_called()
            fields = (*snapshots.ADMISSION_BINDINGS, 'syncAdmissionSha256', 'schemaVersion', 'privateSourceDevice',
                      'privateSourceInode', 'sourceHead', 'chromiumTree', 'v8Tree',
                      'profile', 'objects', 'payloads', 'verifiedGcsSha256')
            for name in fields:
                for value in (None, True, [], 'wrong'):
                    with self.subTest(field=name, value=value), self.assertRaises(ValueError):
                        validate_gcs_receipt({**fixture.gcs, name: value}, fixture.admission,
                                             'apk', fixture.job, verified=fixture.identities)
            for mutation in ('missing-archive', 'duplicate-archive', 'bool-generation',
                             'escaping-path', 'noncanonical-path', 'missing-runtime', 'missing-manifest'):
                receipt = copy.deepcopy(fixture.gcs)
                if mutation == 'missing-archive':
                    receipt['objects'].pop()
                elif mutation == 'duplicate-archive':
                    receipt['objects'].append(copy.deepcopy(receipt['objects'][0]))
                elif mutation == 'bool-generation':
                    receipt['objects'][0]['generation'] = True
                elif mutation == 'escaping-path':
                    receipt['objects'][0]['destination'] = 'src/../outside'
                elif mutation == 'noncanonical-path':
                    receipt['objects'][0]['destination'] = 'src//compiler-clang'
                elif mutation == 'missing-runtime':
                    receipt['objects'][1]['role'] = 'clang'
                else:
                    receipt['payloads'].pop(next(iter(receipt['payloads'])))
                receipt['verifiedGcsSha256'] = snapshots.receipt_digest({k: v for k, v in receipt.items() if k != 'verifiedGcsSha256'})
                with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                    validate_gcs_receipt(receipt, fixture.admission, 'apk', fixture.job, verified=fixture.identities)

    def test_webui_gcs_roles_require_the_exact_linux_destinations_and_bucket(self):
        with tempfile.TemporaryDirectory() as directory:
            _, admission = self.registered_fixture(Path(directory).resolve())
            rows = admission['gcsObjects']
            for role, path in snapshots.NODE_GCS_DESTINATIONS.items():
                for key, replacement in (('bucket', 'fixture'), ('role', 'other-tool'),
                                         ('destination', path + '-stale')):
                    changed = [{**item, key: replacement} if item['role'] == role else item for item in rows]
                    with self.subTest(role=role, field=key), self.assertRaisesRegex(ValueError, 'WebUI Node'):
                        snapshots.selected_gcs_destinations({**admission, 'gcsObjects': changed})

    def test_linux_host_sysroot_is_required_even_when_provider_receipts_agree(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = self.private_fixture(Path(directory).resolve())
            other = [row for row in fixture.admission['gcsObjects'] if row != HOST_SYSROOT]
            wrong_fields = {'role': 'cross-sysroot', 'bucket': 'other-bucket',
                            'destination': HOST_SYSROOT['destination'].replace('amd64', 'arm64'),
                            'objectName': 'other-archive', 'sha256': 'a' * 64, 'size': 1, 'generation': 1}
            replacements = [[]] + [[{**HOST_SYSROOT, field: wrong}] for field, wrong in wrong_fields.items()]
            for sysroot in replacements:
                admission = {**fixture.admission, 'gcsObjects': other + sysroot}
                receipt = {**fixture.gcs, **snapshots.receipt_admission_binding(admission),
                           'objects': admission['gcsObjects'],
                           'payloads': {row['destination']: 'a' * 64 for row in admission['gcsObjects']}}
                receipt.pop('verifiedGcsSha256')
                receipt['verifiedGcsSha256'] = snapshots.receipt_digest(receipt)
                with self.subTest(sysroot=sysroot):
                    with self.assertRaisesRegex(ValueError, 'Linux host sysroot'):
                        snapshots.validate_sync_admission(fixture.site, admission, admission['productCommit'])
                    with self.assertRaisesRegex(ValueError, 'Linux host sysroot'):
                        validate_gcs_receipt(receipt, admission, 'apk', fixture.job,
                                             verified=fixture.identities, verify_payloads=False)

    def test_patched_private_head_keeps_the_original_donor_for_tool_verification(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = self.private_fixture(Path(directory).resolve())
            (fixture.job / 'src/BUILD.gn').write_text('patched private source')
            snapshot_git(fixture.job / 'src', 'add', 'BUILD.gn')
            snapshot_git(fixture.job / 'src', '-c', 'user.name=Fixture', '-c', 'user.email=test@example.invalid',
                         '-c', 'commit.gpgSign=false', 'commit', '-qm', 'private patch')
            fixture.identities.update(snapshots.source_identity(fixture.job))
            fixture.dependency.update(fixture.identities)
            fixture.gcs.update(fixture.identities)
            fixture.gcs['verifiedGcsSha256'] = snapshots.receipt_digest({k: v for k, v in fixture.gcs.items() if k != 'verifiedGcsSha256'})
            self.assertNotEqual(fixture.identities['sourceHead'], fixture.admission['donorHead'])
            with self.verification_environment(fixture):
                inputs = verify_private_inputs(fixture.job, fixture.site, fixture.identities, 'apk')
                snapshots.seal_private_inputs(fixture.job, inputs)
                with (fixture.site / '.aegis-cipd.lock').open('rb') as lease:
                    snapshots.revalidate_private_inputs(fixture.job, inputs, descriptor=lease.fileno())
            self.assertEqual(fixture.installed.call_args.args[4], fixture.admission['donorHead'])
            self.assertEqual(inputs['sourceHead'], fixture.identities['sourceHead'])
            self.assertEqual(snapshot_git(fixture.site / 'src', 'rev-parse', 'HEAD').decode().strip(),
                             fixture.admission['donorHead'])

    def test_sealed_private_lease_rejects_missing_inputs_and_compiler_tampering(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = self.private_fixture(Path(directory).resolve())
            with self.verification_environment(fixture), (fixture.site / '.aegis-cipd.lock').open('rb') as lease:
                with self.assertRaisesRegex(ValueError, 'requires sealed'):
                    snapshots.check_snapshot_lease(fixture.job, fixture.job / 'src', lease.fileno(),
                                                   require_inputs=True, profile='apk')
                inputs = verify_private_inputs(fixture.job, fixture.site, fixture.identities, 'apk')
                context = snapshots.seal_private_inputs(fixture.job, inputs)
                self.assertEqual(context['buildInputs'], inputs)
                snapshots.check_snapshot_lease(fixture.job, fixture.job / 'src', lease.fileno(),
                                               require_inputs=True, profile='apk')
                with self.assertRaisesRegex(ValueError, 'profile'):
                    snapshots.check_snapshot_lease(fixture.job, fixture.job / 'src', lease.fileno(),
                                                   require_inputs=True, profile='aab')
                for name, message in (('src/compiler-rust/binary', 'GCS payload'),
                                      ('src/buildtools/linux64/gn', 'CIPD payload'),
                                      (GCLIENT_ARGS, 'gclient_args.gni')):
                    compiler = fixture.job / name
                    original = compiler.read_bytes()
                    compiler.write_bytes(b'tampered compiler')
                    with self.subTest(compiler=name), self.assertRaisesRegex(ValueError, message):
                        snapshots.check_snapshot_lease(fixture.job, fixture.job / 'src', lease.fileno(),
                                                       require_inputs=True, profile='apk')
                    compiler.write_bytes(original)
                fixture.driver['git'].return_value = 'f' * 40
                with self.assertRaisesRegex(ValueError, 'product or site'):
                    snapshots.revalidate_private_inputs(fixture.job, inputs, descriptor=lease.fileno())
                fixture.driver['git'].return_value = inputs['productCommit']
                fixture.driver['product_status'].return_value = ' M product-input'
                with self.assertRaisesRegex(ValueError, 'product files changed'):
                    snapshots.revalidate_private_inputs(fixture.job, inputs, descriptor=lease.fileno())
                fixture.driver['product_status'].return_value = ''
                fixture.dependency['gitDependenciesSha256'] = 'e' * 64
                with self.assertRaisesRegex(ValueError, 'gitDependenciesSha256'):
                    snapshots.revalidate_private_inputs(fixture.job, inputs, descriptor=lease.fileno())
                fixture.dependency['gitDependenciesSha256'] = inputs['gitDependenciesSha256']
                (fixture.job / 'src/BUILD.gn').write_text('changed source head')
                snapshot_git(fixture.job / 'src', 'add', 'BUILD.gn')
                snapshot_git(fixture.job / 'src', '-c', 'user.name=Fixture', '-c', 'user.email=test@example.invalid',
                             '-c', 'commit.gpgSign=false', 'commit', '-qm', 'changed after seal')
                with self.assertRaisesRegex(ValueError, 'source identity changed'):
                    snapshots.revalidate_private_inputs(fixture.job, inputs, descriptor=lease.fileno())

    def test_generated_gn_settings_require_admitted_bytes_at_the_physical_path(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            fixture = self.private_fixture(root, profile='aab')
            args = fixture.job / GCLIENT_ARGS
            with self.verification_environment(fixture):
                args.write_bytes(b'fixture_android_enabled = false\n')
                with self.assertRaisesRegex(ValueError, 'gclient_args.gni'):
                    verify_private_inputs(fixture.job, fixture.site, fixture.identities, 'aab')
                fixture.installed.assert_not_called()
                args.write_bytes(GCLIENT_ARGS_BYTES)
                inputs = verify_private_inputs(fixture.job, fixture.site, fixture.identities, 'aab')
                self.assertEqual(inputs['gclientArgsSha256'], fixture.admission['gclientArgsSha256'])
                snapshots.seal_private_inputs(fixture.job, inputs)
                output = fixture.site / 'src/out/AegisAndroidDelivery-41-1'
                record_snapshot(fixture.site, output, fixture.job, inputs)
                self.assertEqual(retained_snapshot(fixture.site, output, root)['verified'], inputs)
                assets = [(LASTCHANGE, 'LASTCHANGE'), (DAWN_VERSION, 'DAWN_VERSION'), *(
                    (name + '/binary', 'GCS payload') for name in snapshots.NODE_GCS_DESTINATIONS.values())]
                for path, message in assets:
                    asset = fixture.job / path
                    original = asset.read_bytes()
                    asset.write_bytes(b'synthetic bytes changed after sealing')
                    with self.subTest(path=path), self.assertRaisesRegex(ValueError, message):
                        retained_snapshot(fixture.site, output, root)
                    asset.write_bytes(original)
                args.rename(args.with_name('identical.gni'))
                with self.assertRaisesRegex(ValueError, 'gclient_args.gni'):
                    retained_snapshot(fixture.site, output, root)
                args.symlink_to('identical.gni')
                with self.assertRaisesRegex(ValueError, 'gclient_args.gni'):
                    retained_snapshot(fixture.site, output, root)

    def test_changed_donor_hook_output_is_rejected_before_copy_or_staging(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            site, admission = self.registered_fixture(root)
            parent = root / 'private'
            parent.mkdir(mode=0o700)
            (site / LASTCHANGE).write_bytes(b'stale fixture LASTCHANGE')
            driver = {'git': Mock(return_value=admission['productCommit'])}
            with (patch('android_build_snapshot.preflight_private_build', return_value=driver),
                  patch('android_build_snapshot.copy_source') as copying,
                  self.assertRaisesRegex(ValueError, 'LASTCHANGE')):
                create_snapshot(site, parent, minimum_free_gib=0, admission=admission)
            copying.assert_not_called()
            self.assertEqual(list(parent.iterdir()), [])

            # Recheck at copy time if a sync account changes the file after admission.
            job = parent / 'android-build-fixture'
            (job / 'src').mkdir(parents=True)
            with snapshots.open_directory(site / 'src') as source:
                with self.assertRaisesRegex(ValueError, 'LASTCHANGE'):
                    snapshots.copy_generated_files(source, job, admission, 0)
            self.assertFalse((job / LASTCHANGE).exists())
            self.assertEqual(list(job.iterdir()), [job / 'src'])

    def test_copies_and_revalidates_the_admitted_dawn_version(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            site, admission = self.registered_fixture(root)
            job = root / 'android-build-fixture'
            (job / 'src').mkdir(parents=True)
            with snapshots.open_directory(site / 'src') as source:
                snapshots.copy_generated_files(source, job, admission, 0)
            version = job / DAWN_VERSION
            self.assertEqual(version.read_bytes(), (site / DAWN_VERSION).read_bytes())
            with snapshots.open_directory(job / 'src') as source:
                snapshots.validate_generated_files(source, admission, private=True)
                version.write_bytes(b'changed after copying')
                with self.assertRaisesRegex(ValueError, 'DAWN_VERSION differs'):
                    snapshots.validate_generated_files(source, admission, private=True)

    def test_nested_cipd_destinations_are_installed_from_authenticated_staging(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = self.private_fixture(Path(directory).resolve())
            parent = 'src/buildtools/linux64'
            child = parent + '/support'
            fixture.required[child] = [{'package': 'fixture/support', 'instance_id': 'support-instance'}]
            fixture.inventory['packages'].append({'directory': child, 'package': 'fixture/support',
                                                  'instance': 'support-instance', 'files': 1})
            fixture.inventory['verifiedCipdSha256'] = snapshots.receipt_digest(fixture.inventory['packages'])
            original_staging = fixture.installed.side_effect

            def stage(*args, reserve):
                self.assertFalse((fixture.job / parent).exists())
                receipt = original_staging(*args, reserve=reserve)
                support = args[-1] / child
                support.mkdir()
                (support / 'runtime').write_bytes(b'authenticated support')
                return receipt

            fixture.installed.side_effect = stage
            with self.verification_environment(fixture):
                inputs = verify_private_inputs(fixture.job, fixture.site, fixture.identities, 'apk')
            self.assertEqual((fixture.job / parent / 'gn').read_bytes(), b'authenticated tool')
            self.assertEqual((fixture.job / child / 'runtime').read_bytes(), b'authenticated support')
            self.assertEqual(inputs['privateCipdPayloadSha256'], payload_digest(fixture.job, fixture.required))
            self.assertEqual(fixture.installed.call_args.kwargs['reserve'], 0)

    def test_payload_links_cannot_hide_compilers_outside_the_authenticated_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            job = Path(directory).resolve()
            (job / 'src/compiler').mkdir(parents=True)
            (job / 'src/unverified').mkdir()
            (job / 'src/unverified/compiler').write_bytes(b'changed compiler')
            (job / 'src/compiler/compiler').symlink_to('../unverified/compiler')
            with self.assertRaisesRegex(ValueError, 'authenticated directory'):
                payload_digest(job, ['src/compiler'])

    def test_payload_digest_accepts_internal_dangling_links_and_binds_link_text(self):
        with tempfile.TemporaryDirectory() as directory:
            job = Path(directory).resolve()
            root = job / 'src/ndk'
            root.mkdir(parents=True)
            link = root / 'libc++.so'
            link.symlink_to('libc++_shared.so')
            first = payload_digest(job, ['src/ndk'])
            link.unlink()
            link.symlink_to('other-missing.so')
            self.assertNotEqual(first, payload_digest(job, ['src/ndk']))
            link.unlink()
            link.symlink_to('../outside-missing.so')
            with self.assertRaisesRegex(ValueError, 'authenticated directory'):
                payload_digest(job, ['src/ndk'])
            link.unlink()
            # Resolving existing ancestors still catches an indirect escape.
            outside = job / 'outside'
            outside.mkdir()
            (root / 'redirect').symlink_to(outside, target_is_directory=True)
            link.symlink_to('redirect/missing')
            with self.assertRaisesRegex(ValueError, 'authenticated directory'):
                payload_digest(job, ['src/ndk'])
            with self.assertRaisesRegex(ValueError, 'physical private payload'):
                payload_digest(job, ['src/ndk/redirect'])

    def test_run_build_refreshes_sealed_context_and_revalidates_before_recording(self):
        original_run = subprocess.run
        cases = [('apk', None), ('internal', None), ('aab', None),
                 ('apk', 'src/compiler-clang/binary'), ('apk', 'src/buildtools/linux64/gn'),
                 ('aab', GCLIENT_ARGS)]
        for profile, tampering in cases:
            with self.subTest(profile=profile, tampering=tampering), tempfile.TemporaryDirectory() as directory:
                fixture = self.private_fixture(Path(directory).resolve(), profile=profile)
                contexts = []
                command = ['fixture-compiler']
                environment = {'CHROMIUM_BUILDTOOLS_PATH': '/hostile/outside/buildtools'}
                name = 'AegisAndroid-2' if profile == 'apk' else 'AegisAndroidInternal'
                if profile == 'internal':
                    command.append('--internal-access-options')
                elif profile == 'aab':
                    command.extend(['--app-bundle', 'beta'])
                    name = 'AegisAndroidDelivery-41-1'
                    product = fixture.admission['productCommit']
                    environment.update(AEGIS_ANDROID_DELIVERY_MARKER='1', GITHUB_RUN_ID='41',
                                       GITHUB_RUN_ATTEMPT='1', GITHUB_SHA=product)
                    public_out = fixture.site / 'src/out' / name
                    public_out.mkdir(parents=True)
                    (public_out / '.aegis-build-owner').write_text(f'41\n{product}\n')
                output = fixture.site / 'src/out' / name
                private_out = fixture.job / 'src/out' / name

                def verify_source(source, **options):
                    self.assertEqual(source, fixture.job / 'src')
                    self.assertEqual(options['private_context'], json.loads((fixture.job / 'origin.json').read_bytes()))
                    contexts.append(copy.deepcopy(options['private_context']))
                    return fixture.identities

                def compile_command(argv, **options):
                    if argv != command:
                        return original_run(argv, **options)
                    sealed = json.loads((fixture.job / 'origin.json').read_bytes())
                    self.assertEqual(sealed['buildInputsSha256'], snapshots.receipt_digest(sealed['buildInputs']))
                    self.assertEqual(sealed['buildInputs']['profile'], profile)
                    self.assertEqual(options['env']['AEGIS_ANDROID_PRIVATE_JOB'], str(fixture.job))
                    self.assertEqual(options['env']['CHROMIUM_BUILDTOOLS_PATH'], str(fixture.job / 'src/buildtools'))
                    self.assertEqual(options['env']['OUT_DIR'], str(private_out))
                    if tampering:
                        (fixture.job / tampering).write_bytes(b'compiler changed during compilation')
                    return subprocess.CompletedProcess(argv, 0)

                with (patch.dict(os.environ, environment),
                      self.verification_environment(fixture),
                      patch('android_build_snapshot.trusted_build_directory'),
                      patch('android_build_snapshot.trusted_program', side_effect=str),
                      patch('android_build_snapshot.check_site_lock'),
                      patch('android_build_snapshot.require_exclusive_build_lease'),
                      patch('android_build_snapshot.create_snapshot', return_value=fixture.job) as copying,
                      patch('android_build_snapshot.runpy.run_path', return_value={'verify_source': verify_source}),
                      patch('android_build_snapshot.subprocess.run', side_effect=compile_command),
                      patch('android_build_snapshot.record_snapshot', wraps=record_snapshot) as recorded):
                    arguments = (fixture.site, output, fixture.job.parent, command)
                    if tampering:
                        with self.assertRaisesRegex(ValueError, 'gclient_args' if tampering == GCLIENT_ARGS else 'payload'):
                            run_build(*arguments)
                        recorded.assert_not_called()
                    else:
                        self.assertEqual(run_build(*arguments), private_out)
                        recorded.assert_called_once()
                        retained = retained_snapshot(fixture.site, output, fixture.job.parent)
                        self.assertEqual(retained['verified']['profile'], profile)
                        self.assertEqual(retained['privateOutput'], str(private_out))
                    self.assertEqual(len(contexts), 2)
                    self.assertEqual(copying.call_args.kwargs['profile'], profile)
                    self.assertNotIn('buildInputs', contexts[0])
                    self.assertIn('buildInputs', contexts[1])

    @unittest.skipUnless(os.name == 'posix' and os.geteuid() != 0, 'Private Android builds require an unprivileged POSIX owner')
    def test_run_build_checks_registered_builder_before_copying(self):
        import fcntl
        import android_cipd

        uid = os.geteuid()
        for registered_builder in (False, True):
            with self.subTest(registered_builder=registered_builder), tempfile.TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                site, admission = self.registered_fixture(root)
                storage = root / 'private'
                storage.mkdir(mode=0o700)
                output = site / 'src/out/AegisAndroid'
                output.parent.mkdir()
                before = storage.stat(), output.parent.stat()
                donor = (site / 'src').stat()
                fstat = os.fstat
                command = ['fixture-compiler']
                inputs = {'profile': 'apk'}
                driver = {'git': Mock(return_value=admission['productCommit'])}
                registration = {'siteId': admission['siteId'], 'syncUid': uid + 1,
                                'buildUid': uid if registered_builder else uid + 2}

                def split_donor_owner(fd):
                    entry = fstat(fd)
                    if os.path.samestat(entry, donor):
                        fields = list(entry)
                        fields[4] = registration['syncUid']
                        return os.stat_result(fields)
                    return entry

                def compile_fixture(argv, *, env, check, pass_fds):
                    self.assertEqual(argv, command)
                    self.assertTrue(check)
                    self.assertEqual(pass_fds, (8,))
                    job = Path(env['AEGIS_ANDROID_PRIVATE_JOB'])
                    self.assertEqual((job / 'src/BUILD.gn').read_text(), 'verified source')
                    private_out = Path(env['OUT_DIR'])
                    private_out.mkdir(parents=True)
                    (private_out / 'fixture.apk').write_bytes(b'synthetic APK')

                compiler = Mock(side_effect=compile_fixture)
                with ((site / '.aegis-cipd.lock').open('r+b') as lease,
                      patch.dict(os.environ, AEGIS_ANDROID_MIN_FREE_GB='0', DEPOT_TOOLS_DIR=str(root)),
                      patch.object(android_cipd, 'site_registration', return_value=registration),
                      patch.object(os, 'fstat', side_effect=split_donor_owner),
                      patch.multiple(snapshots, trusted_build_directory=Mock(side_effect=Path), trusted_program=Mock(),
                                     site_lock_mode=Mock(return_value='exclusive'),
                                     check_site_lock=Mock(side_effect=lambda site, fd:
                                                          android_cipd.check_site_lock(site, lease.fileno())),
                                     preflight_private_build=Mock(return_value=driver),
                                     scoped_git_trust=Mock(return_value=[]),
                                     admit_registered_sync=Mock(return_value=admission),
                                     admitted_package_pins=Mock(return_value={}), required_packages=Mock(return_value={})),
                      patch.object(snapshots.tempfile, 'mkdtemp', wraps=tempfile.mkdtemp) as allocate,
                      patch.object(snapshots, 'copy_source', wraps=copy_source) as copying,
                      patch.object(snapshots.runpy, 'run_path', return_value={'verify_source': Mock(return_value={})}),
                      patch.object(snapshots, 'verify_private_inputs', return_value=inputs),
                      patch.object(snapshots, 'seal_private_inputs', side_effect=lambda job, _: snapshots.read_private_context(job)),
                      patch.object(snapshots, 'revalidate_private_inputs'),
                      patch.object(snapshots, 'subprocess', SimpleNamespace(run=compiler, check_output=subprocess.check_output,
                                                                           Popen=subprocess.Popen, PIPE=subprocess.PIPE))):
                    fcntl.flock(lease, fcntl.LOCK_EX)
                    if registered_builder:
                        private_out = run_build(site, output, storage, command)
                        self.assertEqual((private_out / 'fixture.apk').read_bytes(), b'synthetic APK')
                        self.assertEqual(retained_snapshot(site, output, storage)['privateOutput'], str(private_out))
                        allocate.assert_any_call(prefix='android-build-', dir=storage)
                        copying.assert_called_once()
                        compiler.assert_called_once()
                    else:
                        with self.assertRaisesRegex(ValueError, 'administrator-registered build UID'):
                            run_build(site, output, storage, command)
                        allocate.assert_not_called()
                        copying.assert_not_called()
                        compiler.assert_not_called()
                        self.assertEqual(list(storage.iterdir()), [])
                        self.assertEqual(list(output.parent.iterdir()), [])
                        self.assertFalse(snapshots.private_provenance_path(site, output).exists())
                        for path, previous in zip((storage, output.parent), before):
                            current = path.stat()
                            self.assertTrue(os.path.samestat(previous, current), path)
                            self.assertEqual(previous.st_mtime_ns, current.st_mtime_ns, path)

    def test_run_build_passes_validated_depot_tools_after_alias_is_removed(self):
        original_run = subprocess.run
        validate_directory = snapshots.trusted_build_directory
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            fixture = self.private_fixture(root)
            depot_tools = root / 'depot tools'
            depot_tools.mkdir(mode=0o755)
            alias = root / 'depot-tools-alias'
            alias.symlink_to(depot_tools, target_is_directory=True)
            output = fixture.site / 'src/out/AegisAndroid'
            command = ['fixture-compiler']
            inherited_path = os.environ.get('PATH', os.defpath)

            def validate(path):
                return validate_directory(path) if path == alias else path

            def create_snapshot(*args, **options):
                alias.unlink()
                return fixture.job

            def dispatch(argv, **options):
                if argv != command:
                    return original_run(argv, **options)
                self.assertFalse(alias.is_symlink())
                self.assertEqual(options['env']['DEPOT_TOOLS_DIR'], str(depot_tools))
                entries = options['env']['PATH'].split(os.pathsep)
                self.assertEqual(entries[1:], inherited_path.split(os.pathsep))
                self.assertNotIn(str(alias), entries)
                self.assertEqual(options['pass_fds'], (8,))
                return subprocess.CompletedProcess(argv, 0)

            with (patch.dict(os.environ, DEPOT_TOOLS_DIR=str(alias), PATH=inherited_path),
                  self.verification_environment(fixture),
                  patch('android_build_snapshot.trusted_build_directory', side_effect=validate) as trusted_directories,
                  patch('android_build_snapshot.trusted_program'),
                  patch('android_build_snapshot.check_site_lock'),
                  patch('android_build_snapshot.require_exclusive_build_lease'),
                  patch('android_build_snapshot.create_snapshot', side_effect=create_snapshot),
                  patch('android_build_snapshot.runpy.run_path',
                        return_value={'verify_source': Mock(return_value=fixture.identities)}),
                  patch('android_build_snapshot.subprocess.run', side_effect=dispatch),
                  patch('android_build_snapshot.record_snapshot')):
                self.assertEqual(run_build(fixture.site, output, root, command), fixture.job / 'src/out/AegisAndroid')
                trusted_directories.assert_any_call(alias)

    def test_run_build_pins_validated_git_and_bash_across_symlink_retargeting(self):
        original_run = subprocess.run
        real_trusted_program = snapshots.trusted_program
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            fixture = self.private_fixture(root)
            protected_bin, mutable_bin, hostile_bin = root / 'protected-bin', root / 'mutable-bin', root / 'hostile-bin'
            depot_tools = root / 'depot-tools'
            for folder in (protected_bin, mutable_bin, hostile_bin, depot_tools):
                folder.mkdir(mode=0o755)
            real_git = Path(shutil.which('git')).resolve(strict=True)
            real_bash = Path('/bin/bash' if Path('/bin/bash').is_file() else shutil.which('bash')).resolve(strict=True)
            for name, source_bin in (('git', real_git), ('bash', real_bash)):
                target = protected_bin / name
                target.write_text(f'#!/bin/sh\nexec "{source_bin}" "$@"\n')
                target.chmod(0o755)
                (mutable_bin / name).symlink_to(target)
                hostile = hostile_bin / name
                hostile.write_text(f'#!/bin/sh\ntouch "{root / ("hostile-" + name)}"\nexit 91\n')
                hostile.chmod(0o755)

            output = fixture.site / 'src/out/AegisAndroid'
            retargeted = False

            def create_and_retarget(*args, **options):
                nonlocal retargeted
                for name in ('git', 'bash'):
                    link = mutable_bin / name
                    link.unlink()
                    link.symlink_to(hostile_bin / name)
                retargeted = True
                return fixture.job

            def verify_source(*args, **options):
                self.assertTrue(retargeted)
                resolved_git = Path(shutil.which('git')).resolve(strict=True)
                self.assertEqual(resolved_git, protected_bin / 'git')
                return fixture.identities

            def verify_inputs(job, site, verified, profile):
                self.assertTrue(retargeted)
                self.assertEqual(snapshots._PINNED_EXECUTABLES['git'], str(protected_bin / 'git'))
                return {'privateCipdPayloadSha256': payload_digest(job, [])}

            def compile_child(argv, *, env, check, pass_fds):
                self.assertEqual(pass_fds, (8,))
                self.assertEqual(argv[0], str(protected_bin / 'bash'))
                return original_run(argv, env=env, check=check, cwd=root)

            with self.assertRaisesRegex(ValueError, 'Missing required build executable'):
                real_trusted_program('')
            with self.assertRaisesRegex(ValueError, 'Missing required build executable'):
                snapshots.trusted_executable('aegis-missing-build-executable')

            inherited_path = f'{mutable_bin}{os.pathsep}{os.environ.get("PATH", os.defpath)}'
            for compiler_entry in ('bash', str(mutable_bin / 'bash')):
                retargeted = False
                child_marker = root / 'child-ok'
                if child_marker.exists():
                    child_marker.unlink()
                for name in ('git', 'bash'):
                    link = mutable_bin / name
                    if os.path.lexists(link):
                        link.unlink()
                    link.symlink_to(protected_bin / name)
                command = [compiler_entry, '-c', 'git --version >/dev/null && bash -c "printf pinned > child-ok"']
                with (patch.dict(os.environ, DEPOT_TOOLS_DIR=str(depot_tools), PATH=inherited_path),
                      patch.object(snapshots, 'trusted_build_directory', side_effect=lambda path: Path(path).resolve(strict=True)),
                      patch.object(snapshots, 'trusted_program', side_effect=real_trusted_program),
                      patch.object(snapshots, 'require_exclusive_build_lease'),
                      patch.object(snapshots, 'require_unused_output'),
                      patch.object(snapshots, 'preflight_private_build'),
                      patch.object(snapshots, 'admit_registered_sync'),
                      patch.object(snapshots, 'create_snapshot', side_effect=create_and_retarget),
                      patch.object(snapshots.runpy, 'run_path', return_value={'verify_source': verify_source}),
                      patch.object(snapshots, 'verify_private_inputs', side_effect=verify_inputs),
                      patch.object(snapshots, 'validate_input_seal'),
                      patch.object(snapshots, 'revalidate_private_inputs'),
                      patch.object(snapshots, 'record_snapshot'),
                      patch.object(snapshots.subprocess, 'run', side_effect=compile_child)):
                    self.assertEqual(run_build(fixture.site, output, root, command), fixture.job / 'src/out/AegisAndroid')
                self.assertEqual(child_marker.read_text(), 'pinned')
            self.assertFalse((root / 'hostile-git').exists())
            self.assertFalse((root / 'hostile-bash').exists())

    def test_run_build_keeps_python_imports_out_of_the_sealed_cipd_payload(self):
        original_run = subprocess.run
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            site, job = root / 'site', root / 'private'
            output = site / 'src/out/AegisAndroid'
            relative = 'src/third_party/cpython3/host'
            payload = job / relative
            payload.mkdir(parents=True)
            (payload / 'sealed_tool_probe.py').write_bytes(b'VALUE = 486\n')
            origin = job / 'origin.json'
            origin.write_text('{}')
            origin.chmod(0o600)
            inputs = {'privateCipdPayloadSha256': payload_digest(job, [relative])}
            command = [sys.executable, '-S', '-c',
                       'import sys; sys.path.insert(0, sys.argv[1]); import sealed_tool_probe; '
                       'assert sealed_tool_probe.VALUE == 486', str(payload)]

            def compile_child(argv, *, env, check, pass_fds):
                # The registered site's lease is stubbed. Check the production
                # FD contract before running the real import without that FD.
                self.assertEqual(pass_fds, (8,))
                self.assertEqual(snapshots.read_private_context(job)['buildInputs'], inputs)
                return original_run(argv, env=env, check=check, cwd=root)

            def revalidate(private_job, verified):
                self.assertEqual(payload_digest(private_job, [relative]), verified['privateCipdPayloadSha256'])

            with (patch.dict(os.environ, {'DEPOT_TOOLS_DIR': str(root / 'depot-tools')}, clear=True),
                  patch.object(snapshots, 'trusted_build_directory', side_effect=lambda path: path),
                  patch.object(snapshots, 'trusted_program'),
                  patch.object(snapshots, 'require_exclusive_build_lease'),
                  patch.object(snapshots, 'require_unused_output'),
                  patch.object(snapshots, 'preflight_private_build'),
                  patch.object(snapshots, 'admit_registered_sync'),
                  patch.object(snapshots, 'create_snapshot', return_value=job),
                  patch.object(snapshots.runpy, 'run_path', return_value={'verify_source': Mock(return_value={})}),
                  patch.object(snapshots, 'verify_private_inputs', return_value=inputs),
                  patch.object(snapshots, 'validate_input_seal'),
                  patch.object(snapshots, 'revalidate_private_inputs', side_effect=revalidate) as revalidated,
                  patch.object(snapshots, 'record_snapshot') as recorded,
                  patch.object(snapshots.subprocess, 'run', side_effect=compile_child) as compiler):
                private_out = run_build(site, output, root, command)
            self.assertEqual(private_out, job / 'src/out/AegisAndroid')
            self.assertEqual(compiler.call_args.kwargs['env']['PYTHONDONTWRITEBYTECODE'], '1')
            revalidated.assert_called_once_with(job, inputs)
            recorded.assert_called_once_with(site, output, job, inputs)

    def test_shared_site_read_cannot_enter_outer_or_nested_compilation(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = self.private_fixture(Path(directory).resolve())
            output = fixture.site / 'src/out/AegisAndroid'
            with (patch('android_build_snapshot.site_lock_mode', return_value='shared') as mode,
                  patch('android_build_snapshot.trusted_build_directory'),
                  patch('android_build_snapshot.trusted_program'),
                  patch('android_build_snapshot.preflight_private_build') as preflight):
                with self.assertRaisesRegex(ValueError, 'requires an exclusive inherited site lease'):
                    run_build(fixture.site, output, fixture.job.parent, ['fixture-compiler'])
                with self.assertRaisesRegex(ValueError, 'requires an exclusive inherited site lease'):
                    snapshots.check_snapshot_lease(fixture.job, fixture.job / 'src', 8,
                                                   require_inputs=True, profile='apk', exclusive=True)
                preflight.assert_not_called()
                self.assertEqual(mode.call_count, 2)

    def test_android_access_core_uses_committed_modules_and_retires_only_known_inputs(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            product, src, tools = root / 'product', root / 'site/src', root / 'tools'
            out = src / 'out/Example'
            stage = out.parent / '.aegis-access-input' / out.name
            tools.mkdir()
            src.mkdir(parents=True)
            scripts = product / 'apps/browser/scripts'
            (scripts / 'ci').mkdir(parents=True)
            helper = scripts / 'build-android-access-core.sh'
            shutil.copyfile(Path(__file__).resolve().parents[1] / helper.name, helper)
            shutil.copyfile(Path(__file__).with_name('android_cipd.py'), scripts / 'ci/android_cipd.py')
            inputs = {
                'apps/browser/access-android-core/go.mod': 'go 1.27.4',
                'apps/browser/access-android-core/runtime.go': 'core',
                'apps/ios/EmbeddedCore/bridge/bridge.go': 'bridge$Format:%H$',
                'scripts/licenses/access-core/license': 'notice',
                'scripts/licenses/geosite/license': 'geosite',
                'scripts/licenses/third_party_notices.py':
                    'from pathlib import Path\nroot = Path(__file__).parent\n'
                    'print((root / "access-core/license").read_text(), (root / "geosite/license").read_text())',
            }
            for name, content in inputs.items():
                path = product / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content)
            snapshot_git(product, 'init', '-q')
            commit = self.cli_commit(product, 'Access inputs')
            (product / '.git/info').mkdir(exist_ok=True)
            (product / '.git/info/attributes').write_text(
                'apps/browser/access-android-core/runtime.go export-ignore\n'
                'apps/ios/EmbeddedCore/bridge/bridge.go export-subst\n')
            snapshot_git(product, 'update-index', '--skip-worktree', '--', *inputs)
            for name in inputs:
                (product / name).write_text('changed')
            self.assertFalse(snapshot_git(product, 'status', '--porcelain'))
            compiler = src / 'third_party/llvm-build/Release+Asserts/bin/clang'
            compiler.parent.mkdir(parents=True)
            compiler.touch(mode=0o755)
            go = tools / 'go'
            go.write_text('''#!/bin/sh
set -eu
if [ "$1" = version ]; then echo '{}'; exit; fi
test "$GOTOOLCHAIN" = go1.27.4
while [ "$1" != -o ]; do shift; done
cat runtime.go ../../ios/EmbeddedCore/bridge/bridge.go > "$2"
''')
            go.chmod(0o755)

            def invoke(*options, success=True, relative=None):
                paths = (src, out) if relative is None else ('.', relative)
                result = run_build_shell_fixture(helper, tools, {'HOME': str(root)}, *paths, *options, cwd=src)
                self.assertEqual(result.returncode == 0, success, result.stderr)

            external = root / 'external'
            external.mkdir()
            out.parent.mkdir()
            library = stage / 'libaegis_android_access_core.so'
            notices = stage / 'AegisAccessNotices.txt'
            cleanup = ('--product', product, commit, '--cleanup')
            for redirect in (stage.parent, stage, library, notices):
                redirect.parent.mkdir(parents=True, exist_ok=True)
                redirect.symlink_to(external)
                invoke(success=False)
                invoke(*cleanup, success=False)
                invoke("--cleanup", success=False)
                self.assertTrue(redirect.is_symlink())
                self.assertFalse(list(external.iterdir()))
                redirect.unlink()
            stage.chmod(0o777)
            invoke(success=False)
            stage.chmod(0o700)
            (stage / 'keep').touch()
            host = 'darwin' if sys.platform == 'darwin' else 'linux'
            ndk = root / 'full ndk'
            clang = ndk / f'toolchains/llvm/prebuilt/{host}-x86_64/bin/aarch64-linux-android29-clang'
            clang.parent.mkdir(parents=True)
            clang.touch(mode=0o755)
            invoke('--ndk', ndk)
            self.assertEqual(library.read_text(), 'corebridge$Format:%H$')
            self.assertEqual(notices.read_text(), 'notice geosite\n')
            os.link(library, out / 'copy')
            invoke('--product', product, commit)
            os.link(library, out / 'second-copy')
            invoke(*cleanup)
            self.assertEqual(list(stage.iterdir()), [stage / 'keep'])
            self.assertEqual((out / 'second-copy').stat().st_nlink, 1)
            self.assertEqual((out / 'copy').read_text(), 'corebridge$Format:%H$')
            (stage / 'keep').unlink()
            invoke('--product', product, commit)
            invoke('--cleanup')
            self.assertFalse(stage.exists())
            self.assertTrue(stage.parent.is_dir())

            relative = 'out/Example'
            invoke('--cleanup', relative=relative)
            self.assertFalse(stage.exists())
            invoke('--product', product, commit, relative=relative)
            self.assertEqual(library.read_text(), 'corebridge$Format:%H$')
            redirect = out.parent / 'redirect'
            redirect.symlink_to(external)
            for invalid in ('out/redirect', 'out/redirect/../Example', 'out/../out/Example', '../Example'):
                with self.subTest(output=invalid):
                    invoke(relative=invalid, success=False)
                    invoke('--cleanup', relative=invalid, success=False)
                    self.assertTrue(library.is_file())
                    self.assertFalse(list(external.iterdir()))
            redirect.unlink()
            invoke('--cleanup', relative=relative)
            self.assertFalse(stage.exists())

    def test_build_script_selects_snapshot_gn_and_configured_depot_tools(self):
        """Exercise shell command selection; validation/Ninja are fixture stubs."""
        for bundle, failure in ((False, False), (True, False), (False, True), (True, True)):
            with self.subTest(bundle=bundle, failure=failure), tempfile.TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                browser, job, tools = root / 'browser', root / 'job', root / 'bin'
                scripts = browser / 'scripts'
                scripts.mkdir(parents=True)
                (browser / 'args').mkdir()
                (browser / 'args/aegis-android.gn').write_text('is_debug = false\n')
                original = Path(__file__).resolve().parents[1] / 'build-android.sh'
                shutil.copyfile(original, scripts / original.name)
                (scripts / 'build-android-access-core.sh').write_text('''
stage="$1/out/.aegis-access-input/${2##*/}"
if [ "${3:-}" = --cleanup ]; then
  echo cleanup >> "$FIXTURE_TRACE"
  unlink "$stage/input"
else
  echo core >> "$FIXTURE_TRACE"
  mkdir -p "$stage" "$2"
  touch "$stage/input"
fi
''')
                shutil.copyfile(original.with_name('common.sh'), scripts / 'common.sh')
                (scripts / 'build-android-torrent.sh').write_text('exit 0\n')
                (scripts / 'verify-file-viewer-resources.py').write_text('import sys\nsys.exit(0)\n')
                (browser / 'CHROMIUM_VERSION').write_text('153.0.0.0\n')
                depot_tools = root / 'depot tools'
                depot_tools.mkdir()
                gn = job / 'src/buildtools/linux64/gn'
                gn.parent.mkdir(parents=True)
                gn.write_text('#!/bin/sh\nprintf "%s\\n" "$CHROMIUM_BUILDTOOLS_PATH" > "$GN_USED"\n'
                              'echo gn >> "$FIXTURE_TRACE"\n')
                gn.chmod(0o755)
                (job / '.gclient').write_text("target_os = ['android']\n")
                tools.mkdir()
                for name, body in {
                        'uname': 'case "$1" in -s) echo Linux;; -m) echo x86_64;; esac',
                        'python3': '''case "$1" in
  -ISB) if [ "$4" = "$FIXTURE_RECEIPT" ]; then echo receipt >> "$FIXTURE_TRACE"; exit 95; fi
        if [ "$2" = - ] && [ "$#" = 6 ]; then echo inputs >> "$FIXTURE_TRACE"; fi;;
  */verify-build-source.py) echo source >> "$FIXTURE_TRACE";;
esac''',
                        'autoninja': 'exit 97',
                        'gn': 'touch "$HOSTILE_GN_USED"; exit 99'}.items():
                    tool = tools / name
                    tool.write_text('#!/bin/sh\n' + body + '\n')
                    tool.chmod(0o755)
                ninja = depot_tools / 'autoninja'
                ninja.write_text('''#!/bin/sh
echo ninja >> "$FIXTURE_TRACE"
ln "$2/../.aegis-access-input/${2##*/}/input" "$2/copy" || exit 93
if [ "$FAIL_NINJA" = yes ]; then exit 94; fi
if [ "$3" = chrome_public_apk ]; then
  mkdir -p "$2/apks"
  touch "$2/apks/ChromePublic.apk"
fi
''')
                ninja.chmod(0o755)
                outside = root / 'outside/linux64'
                outside.mkdir(parents=True)
                shutil.copyfile(tools / 'gn', outside / 'gn')
                (outside / 'gn').chmod(0o755)
                env = dict(HOME=str(root), DEPOT_TOOLS_DIR=str(depot_tools),
                           CHROMIUM_ROOT=str(job), AEGIS_ANDROID_PRIVATE_JOB=str(job),
                           AEGIS_ANDROID_MIN_FREE_GB='0', CHROMIUM_BUILDTOOLS_PATH=str(outside.parent),
                           GN_USED=str(root / 'private-gn-used'), HOSTILE_GN_USED=str(root / 'hostile-gn-used'),
                           FIXTURE_TRACE=str(root / 'trace'),
                           FIXTURE_RECEIPT=str(scripts / 'ci/android_apk.py'),
                           GITHUB_RUN_ID='41', GITHUB_RUN_ATTEMPT='1', GITHUB_SHA='a' * 40,
                           AEGIS_ANDROID_VERSION_NAME='0.8.0', AEGIS_ANDROID_VERSION_CODE='41')
                env['OUT_DIR'] = str(job / 'src/out' / ('AegisAndroidDelivery-41-1' if bundle else 'AegisAndroid'))
                args = ('--app-bundle', 'beta') if bundle else ()
                env['FAIL_NINJA'] = 'yes' if failure else 'no'
                result = run_build_shell_fixture(scripts / original.name, tools, env, *args)
                self.assertEqual(result.returncode, 94 if failure else 0, result.stdout + result.stderr)
                self.assertEqual((Path(env['OUT_DIR']) / 'copy').stat().st_nlink, 1)
                steps = ['core', 'gn'] if bundle else ['gn', 'core']
                self.assertEqual((root / 'trace').read_text().splitlines(), ['inputs', 'source', *steps, 'ninja', 'cleanup'])
                self.assertEqual((root / 'private-gn-used').read_text().strip(), str(job / 'src/buildtools'))
                self.assertFalse((root / 'hostile-gn-used').exists())

    def test_apk_shell_accepts_fresh_direct_child_and_rejects_reserved_or_redirected_outputs(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            browser, job, tools = root / 'browser', root / 'job', root / 'bin'
            scripts = browser / 'scripts'
            (scripts / 'ci').mkdir(parents=True)
            (browser / 'args').mkdir()
            (browser / 'args/aegis-android.gn').write_text('is_debug = false\n')
            shutil.copyfile(Path(__file__).resolve().parents[1] / 'build-android.sh', scripts / 'build-android.sh')
            (scripts / 'build-android-access-core.sh').write_text('exit 0\n')
            (scripts / 'build-android-torrent.sh').write_text('exit 0\n')
            # Admission/compiler are stubs; the physical output gate uses real Python.
            (scripts / 'verify-build-source.py').write_text('')
            (scripts / 'verify-file-viewer-resources.py').write_text('')
            (scripts / 'ci/android_build_snapshot.py').write_text(textwrap.dedent('''
                import os

                def check_snapshot_lease(*args, require_inputs, profile, exclusive):
                    assert require_inputs and profile == 'apk' and exclusive
                    if os.environ.get('FIXTURE_SHARED_LEASE') == '1':
                        raise ValueError('requires an exclusive inherited site lease')
            '''))
            (scripts / 'common.sh').write_text('''ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VERSION_FILE="$ROOT_DIR/version"
read_pinned_value() { echo 158.0.8127.92; }
ensure_depot_tools_on_path() { :; }
''')
            gn = job / 'src/buildtools/linux64/gn'
            gn.parent.mkdir(parents=True)
            gn.write_text('#!/bin/sh\necho reached-private-gn\n')
            gn.chmod(0o700)
            (job / '.gclient').write_text("target_os = ['android']\n")
            tools.mkdir()
            (tools / 'python3').symlink_to(sys.executable)
            for name, body in {'uname': 'case "$1" in -s) echo Linux;; -m) echo x86_64;; esac',
                               'autoninja': 'exit 23'}.items():
                tool = tools / name
                tool.write_text('#!/bin/sh\n' + body + '\n')
                tool.chmod(0o700)
            (job / 'src/out').mkdir()
            (job / 'src/out/link').symlink_to(root)
            script = scripts / 'build-android.sh'
            base = {'CHROMIUM_ROOT': str(job), 'AEGIS_ANDROID_PRIVATE_JOB': str(job),
                    'AEGIS_ANDROID_MIN_FREE_GB': '0'}
            for name, accepted in (('AegisAndroid', True), ('AegisAndroid-2', True),
                                   ('nested/output', False), ('AegisAndroidDelivery-41-1', False),
                                   ('bad name', False), ('..escape', False), ('link', False)):
                result = run_build_shell_fixture(script, tools, {**base, 'OUT_DIR': str(job / 'src/out' / name)})
                self.assertEqual(result.returncode, 23 if accepted else 1, result.stdout + result.stderr)
                self.assertEqual('reached-private-gn' in result.stdout, accepted)
            denied = run_build_shell_fixture(script, tools, {
                **base, 'OUT_DIR': str(job / 'src/out/AegisAndroid'), 'FIXTURE_SHARED_LEASE': '1'})
            self.assertNotEqual(denied.returncode, 0, denied.stdout + denied.stderr)
            self.assertIn('requires an exclusive inherited site lease', denied.stderr)
            self.assertNotIn('reached-private-gn', denied.stdout)

    def test_private_source_verifier_reads_fresh_context_and_restores_lease_descriptor(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = self.private_fixture(Path(directory).resolve())
            contexts = []
            with (self.verification_environment(fixture), (fixture.site / '.aegis-cipd.lock').open('rb') as lease):
                try:
                    before = os.fstat(8)
                except OSError:
                    before = None

                def verify_source(source, **options):
                    self.assertTrue(os.path.samestat(os.fstat(8), os.fstat(lease.fileno())))
                    self.assertEqual(options['private_context'], snapshots.read_private_context(fixture.job))
                    contexts.append(copy.deepcopy(options['private_context']))
                    return fixture.identities

                with patch('android_build_snapshot.runpy.run_path', return_value={'verify_source': verify_source}):
                    snapshots.verify_snapshot_source(fixture.job, descriptor=lease.fileno())
                    inputs = verify_private_inputs(fixture.job, fixture.site, fixture.identities, 'apk')
                    snapshots.seal_private_inputs(fixture.job, inputs)
                    snapshots.verify_snapshot_source(fixture.job, descriptor=lease.fileno())
                retained_verify = Mock(return_value=fixture.identities)
                with patch('android_build_snapshot.runpy.run_path', return_value={'verify_source': retained_verify}):
                    snapshots.verify_snapshot_source(fixture.job, descriptor=lease.fileno(),
                                                     retained_site=fixture.site)
                self.assertNotIn('private_context', retained_verify.call_args.kwargs)
                self.assertNotIn('buildInputs', contexts[0])
                self.assertEqual(contexts[1]['buildInputs'], inputs)
                if before is None:
                    with self.assertRaises(OSError):
                        os.fstat(8)
                else:
                    self.assertTrue(os.path.samestat(before, os.fstat(8)))

    def test_candidate_seals_and_checks_private_context_before_gn(self):
        import candidate as ci

        original_run_path = snapshots.runpy.run_path
        for tampering in (False, True):
            with self.subTest(tampering=tampering), tempfile.TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                fixture = self.private_fixture(root, profile='internal')
                evidence = root / 'evidence'
                (evidence / 'upstream').mkdir(parents=True)
                (evidence / 'upstream/latest.json').write_text('{}')
                config = root / 'runner.json'
                config.write_text(json.dumps({'sourceRoot': str(fixture.site / 'src')}))
                config.chmod(0o644)
                fixture.site.chmod(0o755)
                counter = root / 'counter.json'
                counter.write_text('{"number":0}')
                guards = {'android_counter_path': Mock(return_value=counter),
                          'require_sync_solutions': Mock(), 'consume_android_number': Mock()}
                contexts = []

                def git(repository, *arguments, **options):
                    if repository in (ci.ROOT, ci.BROWSER):
                        return fixture.admission['productCommit']
                    if arguments == ('rev-parse', fixture.admission['chromiumBase'] + ':v8'):
                        return fixture.admission['donorV8Head']
                    return snapshot_git(repository, *arguments).decode().strip()

                def verify_source(source, **options):
                    context = options['private_context']
                    self.assertEqual(context, snapshots.read_private_context(fixture.job))
                    self.assertIn('buildInputs', context)
                    contexts.append(context)
                    if tampering:
                        (fixture.job / 'src/compiler-rust/binary').write_bytes(b'changed before GN')
                    return fixture.identities

                def run_path(path, **options):
                    if str(path).endswith('/ci/android_cipd.py'):
                        return guards
                    if str(path).endswith('/verify-build-source.py'):
                        return {'verify_source': verify_source}
                    return original_run_path(path, **options)

                with (self.verification_environment(fixture) as stack,
                      (fixture.site / '.aegis-cipd.lock').open('rb') as lease):
                    changes = [patch.dict(os.environ, {'AEGIS_ANDROID_PRIVATE_BUILD_ROOT': str(root),
                                                       'CHROMIUM_ROOT': str(fixture.site), 'AEGIS_CI_CONFIG': str(config),
                                                       'GITHUB_SHA': fixture.admission['productCommit']}),
                               patch.object(ci, 'product_status', return_value=''),
                               patch.object(ci, 'git', side_effect=git),
                               patch.object(ci.contract, 'load', return_value=({'features': []}, 'b' * 64)),
                               patch.object(ci.contract, 'validate_version', return_value=('0.8.0', 1)),
                               patch.object(ci.platform, 'system', return_value='Linux'),
                               patch.object(ci.platform, 'machine', return_value='x86_64'),
                               patch.object(ci, 'candidate_pin', return_value=({'commit': fixture.admission['chromiumBase']}, root / 'patches')),
                               patch.object(ci, 'candidate_checkout', return_value=nullcontext(lease.fileno())),
                               patch('android_cipd.android_build_uses_private_inputs', return_value=True),
                               patch.object(ci, 'verify_repository_indexes'), patch.object(ci, 'apply_if_base'),
                               patch.object(ci, 'verify_tree', side_effect=[fixture.identities['chromiumTree'], fixture.identities['v8Tree']]),
                               patch.object(ci.shutil, 'disk_usage', return_value=SimpleNamespace(free=1024**5)),
                               patch.object(ci.runpy, 'run_path', side_effect=run_path)]
                    for change in changes:
                        stack.enter_context(change)
                    expected_src = fixture.job / 'src'
                    expected_out = expected_src / 'out/AegisAndroid'
                    torrent_command = ['/bin/bash', ci.BROWSER / 'scripts/build-android-torrent.sh', expected_out]
                    gn_command = [expected_src / 'buildtools/linux64/gn', 'gen', expected_out, '--check']

                    def run_step(command, cwd, *rest, **kwargs):
                        if command == torrent_command and cwd == expected_src:
                            return None
                        if command == gn_command and cwd == expected_src:
                            raise RuntimeError('fixture stopped at admitted GN')
                        raise AssertionError(f'Unexpected candidate command: {command!r} in {cwd!r}')

                    copying = stack.enter_context(patch('android_build_snapshot.create_snapshot', return_value=fixture.job))
                    compiling = stack.enter_context(patch.object(ci, 'run', side_effect=run_step))
                    message = 'GCS payload' if tampering else 'fixture stopped at admitted GN'
                    with self.assertRaisesRegex((ValueError, RuntimeError), message):
                        ci.build('android', evidence)
                    self.assertEqual(copying.call_args.kwargs['descriptor'], lease.fileno())
                    self.assertEqual(copying.call_args.kwargs['profile'], 'internal')
                    self.assertEqual(len(contexts), 1)
                    if tampering:
                        compiling.assert_not_called()
                    else:
                        self.assertEqual(
                            [(invocation.args[0], invocation.args[1], invocation.args[3])
                             for invocation in compiling.call_args_list],
                            [(torrent_command, expected_src, expected_out),
                             (gn_command, expected_src, expected_out)])

    def test_gcs_receipt_rejects_changed_compiler_bytes(self):
        with tempfile.TemporaryDirectory() as directory:
            job = Path(directory)
            admission = {'chromiumBase': 'a' * 40, 'syncConfigSha256': 'b' * 64}
            receipt = self.compiler_fixture(job, admission)
            verified = dict.fromkeys(('sourceHead', 'chromiumTree', 'v8Tree'), 'a' * 40)
            validate_gcs_receipt(receipt, admission, 'apk', job, verified=verified)
            (job / 'src/compiler-rust/binary').write_bytes(b'changed compiler')
            with self.assertRaisesRegex(ValueError, 'payload differs'):
                validate_gcs_receipt(receipt, admission, 'apk', job, verified=verified)

    @unittest.skipUnless(sys.platform.startswith('linux') and os.geteuid() == 0,
                         'isolated Linux fixture requires UIDs and a private mount namespace')
    def test_coordination_and_counter_work_through_bind_aliases_for_a_separate_builder(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            root.chmod(0o755)
            site, alias, storage = root / 'site', root / 'alias', root / 'private'
            site.mkdir()
            (site / 'src/out').mkdir(parents=True)
            for path in (site, site / 'src', site / 'src/out'):
                os.chown(path, 24001, 24003)
                path.chmod(0o755)
            os.chown(site, 0, 0)
            site.chmod(0o1777)  # Administrator-owned shared root, not sync-owned.
            lock = site / '.aegis-cipd.lock'
            lock.touch()
            os.chown(lock, 0, 24003)
            lock.chmod(0o660)
            coordination = site / ('.aegis-producer-site-' + 'ab' * 16)
            coordination.mkdir()
            os.chown(coordination, 24002, 24003)
            coordination.chmod(0o2750)  # Sync's shared group has read/traverse ONLY.
            counter = coordination / 'android-build-counter.json'
            counter.write_text('{"number":0}')
            os.chown(counter, 24002, 24003)
            counter.chmod(0o600)
            registration = site / '.aegis-android-site.json'
            registration.write_text(json.dumps({'schemaVersion': 1, 'siteId': 'ab' * 16,
                                                'syncUid': 24001, 'buildUid': 24002,
                                                'coordinationInode': coordination.stat().st_ino,
                                                'lockInode': lock.stat().st_ino}))
            registration.chmod(0o644)
            alias.mkdir()
            storage.mkdir(mode=0o700)
            os.chown(storage, 24002, 24002)
            drivers = root / 'drivers'
            repo = Path(__file__).resolve().parents[4]
            for relative in ('apps/browser/scripts/ci/candidate.py',
                             'apps/browser/scripts/ci/android_cipd.py',
                             'apps/browser/scripts/ci/android_build_snapshot.py',
                             'apps/browser/scripts/macos_sparkle.py',
                             'apps/browser/scripts/android_version.py',
                             'apps/browser/scripts/release-contract.py'):
                target = drivers / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(repo / relative, target)
            actor = root / 'builder.py'
            actor.write_text(textwrap.dedent('''
                from pathlib import Path
                import os, sys
                sys.path.insert(0, sys.argv[1])
                from candidate import candidate_checkout
                from android_cipd import consume_android_number, site_coordination, android_counter_path
                from android_build_snapshot import registry_path
                site, alias, storage = map(Path, sys.argv[2:5])
                if len(sys.argv) > 5:
                    for view in (site, alias):
                        try:
                            site_coordination(view)
                            android_counter_path(view)
                        except ValueError:
                            pass
                        else:
                            raise AssertionError('missing/replaced/unprotected registration accepted')
                    sys.exit(0)
                first = registry_path(site, site / 'src/out/AegisAndroid', storage)
                second = registry_path(alias, alias / 'src/out/AegisAndroid', storage)
                assert first == second
                with candidate_checkout(site / '.aegis-ci-lock', True) as fd:
                    assert (site_coordination(site) / '.aegis-ci-lock').is_dir()
                    assert not (site / '.aegis-ci-lock').exists()
                    consume_android_number(site, 1, '0.8.0', '41', fd)
                with candidate_checkout(alias / '.aegis-ci-lock', True) as fd:
                    try:
                        consume_android_number(alias, 1, '0.8.0', '42', fd)
                    except ValueError:
                        pass
                    else:
                        raise AssertionError('bind alias reused a consumed number')
                    consume_android_number(alias, 2, '0.8.0', '42', fd)
            '''))
            sync_actor = root / 'sync.py'
            sync_actor.write_text(textwrap.dedent('''
                import os, sys
                from pathlib import Path
                for root in map(Path, sys.argv[1:]):
                    coor = root / ('.aegis-producer-site-' + 'ab' * 16)
                    counter = coor / 'android-build-counter.json'
                    low = root / 'lower-counter'
                    low.write_text('{"number":0}')
                    replacement = root / 'replacement-coordination'
                    replacement.mkdir()
                    attacks = [lambda: counter.write_text('{"number":0}'), counter.unlink,
                               lambda: os.replace(low, counter),
                               lambda: coor.rename(root / 'hidden-coordination'), coor.rmdir,
                               lambda: os.replace(replacement, coor),
                               lambda: (root / '.aegis-cipd.lock').rename(root / 'hidden-lock'),
                               lambda: (root / '.aegis-android-site.json').unlink()]
                    for action in attacks:
                        try: action()
                        except PermissionError: pass
                        else: raise AssertionError('sync changed protected coordination/counter/lock')
                    low.unlink()
                    replacement.rmdir()
            '''))
            namespace = root / 'namespace.py'
            namespace.write_text(textwrap.dedent('''
                import json, os, subprocess, sys
                from pathlib import Path
                subprocess.run(['mount', '--bind', sys.argv[1], sys.argv[2]], check=True)
                builder = ['setpriv', '--reuid=24002', '--regid=24002', '--groups=24003',
                           sys.executable, '-B', *sys.argv[3:]]
                subprocess.run(builder, check=True)
                site, alias = map(Path, sys.argv[1:3])
                coordination = site / ('.aegis-producer-site-' + 'ab' * 16)
                # Exercise real DAC and sticky semantics as the ordinary sync UID,
                # through BOTH whole-site views. No fixture service is contacted.
                subprocess.run(['setpriv', '--reuid=24001', '--regid=24001', '--groups=24003',
                                sys.executable, '-B', str(Path(sys.argv[3]).with_name('sync.py')),
                                str(site), str(alias)], check=True)
                assert json.loads((coordination / 'android-build-counter.json').read_text())['number'] == 2
                # Trusted-administrator fault injection must fail closed, never
                # silently turn a registered site into a legacy site.
                saved = coordination.rename(site / 'saved-coordination')
                subprocess.run([*builder, 'expect-rejection'], check=True)
                coordination.mkdir(mode=0o750)
                os.chown(coordination, 24002, 24003)
                subprocess.run([*builder, 'expect-rejection'], check=True)
                coordination.rmdir()
                saved.rename(coordination)
                for owner, mode in ((24001, 0o2750), (24002, 0o2770)):
                    os.chown(coordination, owner, 24003)
                    coordination.chmod(mode)
                    subprocess.run([*builder, 'expect-rejection'], check=True)
                os.chown(coordination, 24002, 24003)
                coordination.chmod(0o2750)
                registration = site / '.aegis-android-site.json'
                saved = registration.rename(site / 'saved-registration')
                subprocess.run([*builder, 'expect-rejection'], check=True)
                saved.rename(registration)
                site.chmod(0o777)
                subprocess.run([*builder, 'expect-rejection'], check=True)
                site.chmod(0o1777)
            '''))
            subprocess.run(['unshare', '--mount', '--propagation', 'private', sys.executable,
                            '-B', str(namespace), str(site), str(alias), str(actor),
                            str(drivers / 'apps/browser/scripts/ci'), str(site), str(alias), str(storage)], check=True)

    def test_missing_verifier_stops_before_copying(self):
        with tempfile.TemporaryDirectory() as directory:
            candidate = Path(directory) / 'candidate.py'
            candidate.write_text('"""Fixture driver without the private input provider."""\n')

            def fixture_program(path):
                return str(candidate if Path(path).name == 'candidate.py' else path)

            with (patch('android_build_snapshot.trusted_build_directory'),
                  patch('android_build_snapshot.trusted_program', side_effect=fixture_program),
                  patch('android_build_snapshot.require_exclusive_build_lease'),
                  patch('android_build_snapshot.create_snapshot') as copying):
                with self.assertRaisesRegex(ValueError, 'recursive dependency verifier'):
                    run_build(Path('/registered'), Path('/registered/src/out/AegisAndroid'),
                              Path('/private'), ['bash', 'build-android.sh'])
                copying.assert_not_called()

    def test_low_private_space_stops_before_creating_a_job(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / 'site').mkdir()
            parent = root / 'private'
            parent.mkdir(mode=0o700)
            with (patch('android_build_snapshot.preflight_private_build'),
                  patch('android_build_snapshot.current_product_commit', return_value='c' * 40),
                  patch('android_build_snapshot.validate_sync_admission'),
                  patch('android_build_snapshot.admit_registered_sync', return_value=None),
                  patch('android_build_snapshot.shutil.disk_usage', return_value=SimpleNamespace(free=0))):
                with self.assertRaisesRegex(ValueError, 'free-space reserve'):
                    create_snapshot(root / 'site', parent, minimum_free_gib=1)
            self.assertEqual(list(parent.iterdir()), [])

    def test_copy_preserves_the_reserve_when_another_writer_consumes_space(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, output = root / 'source', root / 'private'
            source.write_bytes(b'x' * (9 * 1024 * 1024))
            samples = [SimpleNamespace(free=100 * 1024 * 1024),
                       SimpleNamespace(free=100 * 1024 * 1024), SimpleNamespace(free=0)]
            with patch('android_build_snapshot.shutil.disk_usage', side_effect=samples):
                with self.assertRaisesRegex(ValueError, 'free-space reserve'):
                    copy_regular(source, output, reserve=1024 * 1024)
            self.assertEqual(output.stat().st_size, 8 * 1024 * 1024)

    def test_formal_build_requires_the_recursive_dependency_verifier(self):
        identities = dict.fromkeys(('chromiumBase', 'sourceHead', 'chromiumTree', 'v8Tree'), 'a' * 40)
        with (patch('android_build_snapshot.snapshot_git', return_value=b'a' * 40),
              patch('android_build_snapshot.trusted_program', side_effect=str),
              patch('android_build_snapshot.runpy.run_path', return_value={})):
            with self.assertRaisesRegex(ValueError, 'recursive dependency verifier'):
                verify_private_inputs(Path('/unused'), Path('/unused'), identities, 'apk')

    def test_formal_receipt_binds_private_dependencies_and_tools(self):
        identities = dict.fromkeys(('chromiumBase', 'sourceHead', 'chromiumTree', 'v8Tree'), 'a' * 40)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            job, site, reference = root / 'job', Path('/registered'), root / 'gcs-reference'
            dawn_revision = 'd' * 40
            admission = {'chromiumBase': 'a' * 40, 'syncConfigSha256': 'f' * 64,
                         'siteId': 'a' * 32, 'donorHead': 'e' * 40, 'productCommit': 'c' * 40,
                         'gitDependencies': {snapshots.DAWN: dawn_revision}}
            admission['generatedFiles'] = write_generated_files(job)
            (job / '.gclient').write_text("target_os = ['android']\n")
            admission['gclientSha256'] = hashlib.sha256((job / '.gclient').read_bytes()).hexdigest()
            gcs = self.compiler_fixture(reference, admission)
            binding = {**snapshots.receipt_admission_binding(admission),
                       'privateSourceDevice': (job / 'src').stat().st_dev,
                       'privateSourceInode': (job / 'src').stat().st_ino}
            gcs.update(binding)
            gcs['verifiedGcsSha256'] = snapshots.receipt_digest(
                {key: value for key, value in gcs.items() if key != 'verifiedGcsSha256'})
            dependency_digest = snapshots.receipt_digest(admission['gitDependencies'])
            validator = Mock(return_value={**identities, **binding, 'schemaVersion': 1,
                                          'gitDependenciesSha256': dependency_digest})

            def stage_gcs(private_job, **options):
                self.assertEqual(private_job, job)
                self.assertEqual(options['admission'], admission)
                for destination in gcs['payloads']:
                    shutil.copytree(reference / destination, job / destination)
                return gcs

            driver = {'git': Mock(return_value='c' * 40), 'ANDROID_PRIVATE_INPUTS_API': 2,
                      'admit_android_sync': Mock(), 'verify_android_private_deps': validator,
                      'verify_android_private_gcs': Mock(side_effect=stage_gcs)}
            origin = job / 'origin.json'
            origin.write_text(json.dumps({**binding, 'site': '/registered', 'donorHead': 'e' * 40,
                                          'syncAdmission': admission, 'buildProfile': 'apk'}))
            origin.chmod(0o600)
            required = {'src/buildtools/linux64': [{'package': 'fixture/gn', 'instance_id': 'fixture-instance'}]}
            packages = [{'directory': 'src/buildtools/linux64', 'package': 'fixture/gn',
                         'instance': 'fixture-instance', 'files': 1}]
            for arch in ('amd64', 'arm64'):
                destination = f'{snapshots.DAWN}/tools/golang/linux-{arch}'
                package = f'infra/3pp/tools/go/linux-{arch}'
                instance = f'fixture-go-{arch}'
                required[destination] = [{'package': package, 'instance_id': instance}]
                packages.append({'directory': destination, 'package': package, 'instance': instance, 'files': 1})
            inventory = {'receiptKind': 'tool-inventory', 'chromiumCommit': admission['chromiumBase'],
                         'sourceHead': admission['donorHead'], 'profile': 'apk', 'packages': packages,
                         'verifiedCipdSha256': snapshots.receipt_digest(packages)}

            def installed_tools(*args, reserve):
                tool = args[-1] / 'src/buildtools/linux64'
                tool.mkdir(parents=True)
                (tool / 'gn').write_bytes(b'authenticated tool')
                for arch in ('amd64', 'arm64'):
                    go = args[-1] / snapshots.DAWN / 'tools/golang' / f'linux-{arch}' / 'bin/go'
                    go.parent.mkdir(parents=True)
                    go.write_bytes(f'authenticated Go {arch}'.encode())
                return inventory

            with (patch('android_build_snapshot.snapshot_git', return_value=b'a' * 40),
                  patch('android_build_snapshot.trusted_program', side_effect=str),
                  patch('android_build_snapshot.runpy.run_path', return_value=driver),
                  patch('android_build_snapshot.validate_sync_admission'),
                  patch('android_build_snapshot.read_package_pins', return_value={'dawn': {'revision': dawn_revision}}),
                  patch('android_build_snapshot.required_packages', return_value=required),
                  patch('android_build_snapshot.verify_installation', side_effect=installed_tools) as installed,
                  patch.dict(os.environ, {'CUSTOM_CIPD_CLIENT': sys.executable})):
                receipt = verify_private_inputs(job, site, identities, 'apk')
                self.assertEqual(installed.call_args.args[:2], (site / 'src', site))
                self.assertEqual(installed.call_args.args[4], 'e' * 40)
                self.assertFalse(installed.call_args.args[-1].exists())
                self.assertEqual((job / 'src/buildtools/linux64/gn').read_bytes(), b'authenticated tool')
                for arch in ('amd64', 'arm64'):
                    go = job / snapshots.DAWN / 'tools/golang' / f'linux-{arch}' / 'bin/go'
                    self.assertEqual(go.read_bytes(), f'authenticated Go {arch}'.encode())
                self.assertEqual(receipt['privateCipdPayloadSha256'], payload_digest(job, required))
                installed.reset_mock()
                with patch.dict(os.environ, {'AEGIS_ANDROID_CIPD_ARCHIVES': '/offline'}, clear=True):
                    with self.assertRaisesRegex(ValueError, 'CUSTOM_CIPD_CLIENT'):
                        verify_private_inputs(job, site, identities, 'apk')
                installed.assert_not_called()
            self.assertEqual(receipt['gitDependenciesSha256'], dependency_digest)
            self.assertEqual(receipt['verifiedCipdSha256'], inventory['verifiedCipdSha256'])
            self.assertEqual(receipt['verifiedGcsSha256'], gcs['verifiedGcsSha256'])
            self.assertEqual(receipt['v8Tree'], identities['v8Tree'])
            for role, destination in snapshots.NODE_GCS_DESTINATIONS.items():
                self.assertEqual((job / destination / 'binary').read_bytes(), role.encode())
            self.assertEqual(validator.call_args.args[0], job)
            self.assertEqual(validator.call_args.kwargs['admission'], admission)

    def test_formal_admission_requires_the_same_dawn_revision_as_cipd(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = self.private_fixture(Path(directory).resolve())
            revision = 'a' * 40
            pins = {'dawn': {'revision': revision}}
            with (self.verification_environment(fixture),
                  patch('android_build_snapshot.read_package_pins', return_value=pins)):
                for dependencies in ({}, {snapshots.DAWN: 'b' * 40}):
                    with self.subTest(dependencies=dependencies):
                        origin = snapshots.read_private_context(fixture.job)
                        origin['syncAdmission']['gitDependencies'] = dependencies
                        (fixture.job / 'origin.json').write_text(json.dumps(origin))
                        with self.assertRaisesRegex(ValueError, 'admission must select the pinned Dawn'):
                            verify_private_inputs(fixture.job, fixture.site, fixture.identities, 'apk')
                fixture.installed.assert_not_called()
                fixture.driver['verify_android_private_deps'].assert_not_called()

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
            parent, drivers = root / 'build', root / 'drivers'
            site, admission = self.registered_fixture(root)
            source = site / 'src'
            v8 = source / 'v8'
            for path in (site, *site.rglob('*')):
                os.chown(path, 24001, 24001)
            parent.mkdir(mode=0o700)
            os.chown(parent, 24002, 24002)
            drivers.mkdir()
            for name in ('android_build_snapshot.py', 'android_cipd.py'):
                shutil.copyfile(Path(__file__).with_name(name), drivers / name)
            config = root / 'gitconfig'
            config.write_text(f'[safe]\n\tdirectory = {source}\n\tdirectory = {v8}\n')
            env = {**os.environ, 'PYTHONDONTWRITEBYTECODE': '1', 'GIT_CONFIG_GLOBAL': str(config)}
            # This data-copy fixture supplies only the unavailable provider
            # boundary. Formal admission and compiler paths are tested above.
            program = textwrap.dedent('''
                import json, sys
                from pathlib import Path
                from unittest.mock import patch
                sys.path.insert(0, sys.argv[1])
                from android_build_snapshot import create_snapshot
                site = Path(sys.argv[2])
                admission = json.loads(sys.argv[4])
                with (patch('android_build_snapshot.preflight_private_build'),
                      patch('android_build_snapshot.current_product_commit', return_value='c' * 40),
                      patch('android_build_snapshot.validate_sync_admission'),
                      patch('android_build_snapshot.read_package_pins', return_value={}),
                      patch('android_build_snapshot.required_packages', return_value={}),
                      patch('android_build_snapshot.admit_registered_sync', return_value=admission),
                      patch('android_build_snapshot.check_site_lock')):
                    print(create_snapshot(site, Path(sys.argv[3]), minimum_free_gib=0, admission=admission))
            ''')
            command = [shutil.which('setpriv'), '--reuid=24002', '--regid=24002', '--clear-groups',
                       sys.executable, '-B', '-c', program,
                       str(drivers), str(site), str(parent), json.dumps(admission)]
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
            self.assertEqual((job / 'src/BUILD.gn').read_text(), 'verified source')
            self.assertEqual(snapshot_git(job / 'src', '-c', f'safe.directory={job / "src"}',
                                          'show', 'HEAD:BUILD.gn'), b'verified source')

    def test_copy_rejects_staged_changes_with_head_worktree_bytes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            donor = root / 'donor'
            v8 = donor / 'v8'
            v8.mkdir(parents=True)
            for repository in (donor, v8):
                snapshot_git(repository, 'init', '-q')
                (repository / 'BUILD.gn').write_text('committed input\n')
            v8_head = self.cli_commit(v8, 'V8 fixture')
            snapshot_git(donor, 'update-index', '--add', '--cacheinfo', f'160000,{v8_head},v8')
            self.cli_commit(donor, 'Chromium fixture')

            for label, repository in (('chromium', donor), ('v8', v8)):
                with self.subTest(repository=label):
                    source = repository / 'BUILD.gn'
                    source.write_text('staged input\n')
                    snapshot_git(repository, 'add', 'BUILD.gn')
                    source.write_text('committed input\n')
                    index = repository / '.git/index'
                    original = index.read_bytes()
                    self.assertEqual(snapshot_git(repository, 'ls-files', '-v', '--', 'BUILD.gn'),
                                     b'H BUILD.gn\n')
                    try:
                        with self.assertRaisesRegex(ValueError, 'index differs from HEAD') as error:
                            copy_source(donor, root / label, dependencies={Path('v8'): v8_head})
                        self.assertTrue(str(error.exception).endswith(f': {repository}'))
                        self.assertEqual(index.read_bytes(), original)
                    finally:
                        snapshot_git(repository, 'reset', '-q', 'HEAD', '--', 'BUILD.gn')

    def test_copy_uses_git_executable_modes_for_tracked_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            donor, private = root / 'donor', root / 'private'
            donor.mkdir()
            snapshot_git(donor, 'init', '-q')
            text_file = donor / 'tracked input\tfile'
            script = donor / 'tracked-script'
            for path in (text_file, script):
                path.write_text('fixture\n')
            text_file.chmod(0o644)
            script.chmod(0o744)
            (donor / '.gitignore').write_text('/installed-tool\n')
            self.cli_commit(donor, 'modes fixture')
            text_file.chmod(0o654)
            tool = donor / 'installed-tool'
            tool.write_text('fixture\n')
            tool.chmod(0o610)
            self.assertEqual(snapshot_git(donor, 'status', '--porcelain'), b'')
            copy_source(donor, private)
            self.assertEqual((private / text_file.name).stat().st_mode & 0o777, 0o600)
            self.assertEqual((private / script.name).stat().st_mode & 0o777, 0o700)
            self.assertFalse((private / tool.name).exists())
            self.assertEqual(snapshot_git(private, 'status', '--porcelain'), b'')

            script.chmod(0o654)
            with self.assertRaisesRegex(ValueError, 'different Git mode'):
                copy_source(donor, root / 'dirty-mode')
            script.chmod(0o744)
            text_file.write_bytes(b'fixture\r\n')
            with self.assertRaisesRegex(ValueError, 'differs from its Git blob'):
                copy_source(donor, root / 'dirty-bytes')

    def test_copy_preserves_committed_crlf_bytes_in_selected_repositories(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            donor, private = root / 'donor', root / 'private'
            donor.mkdir()
            snapshot_git(donor, 'init', '-q', '--template=')
            source = donor / 'scripts'
            source.mkdir()
            (source / '.gitattributes').write_text('*.sh text eol=crlf\n')
            script = source / 'fixture\tinput.sh'
            script.write_bytes(b'line one\nline two\nno final newline')
            script.chmod(0o755)
            root_head = self.cli_commit(donor, 'explicit CRLF fixture')

            dependency = Path('third_party/fixture')
            nested = donor / dependency
            nested.mkdir(parents=True)
            snapshot_git(nested, 'init', '-q', '--template=')
            (nested / '.gitattributes').write_text('README text=auto eol=crlf\n')
            (nested / 'README').write_bytes(b'fixture\n')
            nested_head = self.cli_commit(nested, 'automatic CRLF fixture')
            for repository, path in ((donor, script), (nested, nested / 'README')):
                path.unlink()
                snapshot_git(repository, 'checkout-index', '--', str(path.relative_to(repository)))

            self.assertEqual(script.read_bytes(), b'line one\r\nline two\r\nno final newline')
            self.assertEqual((nested / 'README').read_bytes(), b'fixture\r\n')
            copy_source(donor, private, expected_head=root_head, dependencies={dependency: nested_head})
            relative = script.relative_to(donor)
            self.assertEqual((private / relative).read_bytes(), script.read_bytes())
            self.assertEqual((private / relative).stat().st_mode & 0o777, 0o700)
            self.assertEqual(snapshot_git(private, 'cat-file', 'blob', f'HEAD:{relative}'),
                             b'line one\nline two\nno final newline')
            self.assertEqual((private / dependency / 'README').read_bytes(), b'fixture\r\n')
            self.assertEqual(snapshot_git(private, 'status', '--porcelain', '--untracked-files=no'), b'')
            self.assertEqual(snapshot_git(private / dependency, 'status', '--porcelain'), b'')

    def test_copy_rejects_eol_drift_and_uncommitted_attribute_sources(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            donor = root / 'donor'
            donor.mkdir()
            snapshot_git(donor, 'init', '-q', '--template=')
            (donor / '.gitattributes').write_text('explicit text eol=crlf\n'
                                                  'disabled -text eol=crlf\n'
                                                  'binary text=auto eol=crlf\n')
            (donor / '.gitignore').write_text('/config-only/.gitattributes\n')
            (donor / 'config-only').mkdir()
            fixtures = {'explicit': (b'first\nsecond\n', b'first\r\nsecond\n'),
                        'disabled': (b'first\n', b'first\r\n'),
                        'binary': (b'\0first\n', b'\0first\r\n'),
                        'config-only/input': (b'first\n', b'first\r\n')}
            for name, (original, _) in fixtures.items():
                (donor / name).write_bytes(original)
            self.cli_commit(donor, 'EOL rejection fixtures')
            (donor / 'config-only/.gitattributes').write_text('input text eol=crlf\n')
            (donor / '.git/info').mkdir()
            (donor / '.git/info/attributes').write_text('config-only/input text eol=crlf\n')
            config = root / 'config'
            (config / 'git').mkdir(parents=True)
            (config / 'git/attributes').write_text('config-only/input text eol=crlf\n')
            snapshot_git(donor, 'config', 'core.autocrlf', 'true')

            with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(config)}):
                for number, (name, (original, drifted)) in enumerate(fixtures.items()):
                    with self.subTest(name=name):
                        path = donor / name
                        path.write_bytes(drifted)
                        try:
                            with self.assertRaisesRegex(ValueError, 'differs from its Git blob') as error:
                                copy_source(donor, root / f'drift-{number}')
                            self.assertTrue(str(error.exception).endswith(f'/drift-{number}/{name}'))
                        finally:
                            path.write_bytes(original)

    def test_copy_materializes_unselected_gitlinks_as_empty_directories(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            donor, private = root / 'donor', root / 'private'
            donor.mkdir()
            snapshot_git(donor, 'init', '-q', '--template=')
            selected = Path('third_party/selected')
            unselected = Path('other/unselected')
            absent = Path('platform/absent')
            revisions = {}
            for path in (selected, unselected):
                repository = donor / path
                repository.mkdir(parents=True)
                snapshot_git(repository, 'init', '-q', '--template=')
                (repository / 'README').write_text(f'fixture for {path}\n')
                revisions[path] = self.cli_commit(repository, 'dependency fixture')
                snapshot_git(donor, 'update-index', '--add', '--cacheinfo', f'160000,{revisions[path]},{path}')
            (donor / absent).mkdir(parents=True)
            snapshot_git(donor, 'update-index', '--add', '--cacheinfo', f'160000,{revisions[unselected]},{absent}')
            head = self.cli_commit(donor, 'Gitlink fixtures')
            (donor / absent).rmdir()
            (donor / unselected / 'ignored-by-selection').write_text('donor-only fixture\n')

            with patch('android_build_snapshot.donor_git', wraps=snapshots.donor_git) as opened:
                copy_source(donor, private, expected_head=head, dependencies={selected: revisions[selected]})
            self.assertEqual([call.args[3] for call in opened.call_args_list], [Path(), selected])
            self.assertEqual(snapshot_git(private, 'ls-files', '--stage', '-z'),
                             snapshot_git(donor, 'ls-files', '--stage', '-z'))
            for path in (unselected, absent):
                placeholder = private / path
                self.assertTrue(placeholder.is_dir())
                self.assertEqual(list(placeholder.iterdir()), [])
            self.assertTrue((private / selected / 'README').is_file())
            self.assertEqual(snapshot_git(private, 'status', '--porcelain', '--ignore-submodules=none'), b'')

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
            snapshot_git(donor, 'init', '-q')
            (donor / 'live-input').symlink_to('../maintenance')
            self.cli_commit(donor, 'tracked link')
            with self.assertRaisesRegex(ValueError, 'escapes the source'):
                copy_source(donor, root / 'private')

    def test_copy_uses_physical_directory_descriptors_for_worktree_and_gitfile(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            donor, private = root / 'donor', root / 'private'
            donor.mkdir()
            snapshot_git(donor, 'init', '-q')
            (donor / 'BUILD.gn').write_text('fixture root')
            self.cli_commit(donor, 'root')
            nested = donor / 'third_party/dependency'
            nested.mkdir(parents=True)
            metadata = donor / '.git/modules/dependency'
            metadata.parent.mkdir()
            subprocess.run(['git', 'init', '-q', '--separate-git-dir', str(metadata), str(nested)], check=True)
            (nested / 'README').write_text('fixture nested worktree')
            head = self.cli_commit(nested, 'dependency')
            pointer = nested / '.git'
            original = 'gitdir: ' + os.path.relpath(metadata, nested) + '\n'
            pointer.write_text(original)
            index = (metadata / 'index').read_bytes()

            git_config = root / 'gitconfig'
            git_config.write_text(f'[safe]\n\tdirectory = {donor}\n\tdirectory = {nested}\n')
            with self.assertRaisesRegex(ValueError, 'admitted revision'):
                copy_source(donor, root / 'wrong-revision', dependencies={nested.relative_to(donor): '0' * 40})
            with (patch('android_build_snapshot.copy_regular', wraps=copy_regular) as copying,
                  patch('android_build_snapshot.os.geteuid', return_value=donor.stat().st_uid + 1),
                  patch.dict(os.environ, {'GIT_CONFIG_GLOBAL': str(git_config), 'GIT_CONFIG_COUNT': '0',
                                          'GIT_CONFIG_NOSYSTEM': '1'})):
                copy_source(donor, private, dependencies={nested.relative_to(donor): head})
            self.assertEqual({call.args[0] for call in copying.call_args_list}, {'BUILD.gn', 'README'})
            self.assertTrue(all(call.kwargs['parent'] is not None for call in copying.call_args_list))
            self.assertEqual(snapshot_git(private / 'third_party/dependency', 'rev-parse', 'HEAD').decode().strip(), head)
            self.assertEqual((private / 'third_party/dependency/README').read_text(), 'fixture nested worktree')
            self.assertEqual(pointer.read_text(), original)
            self.assertEqual((metadata / 'index').read_bytes(), index)
            with snapshots.open_directory(donor) as descriptor, self.assertRaisesRegex(ValueError, 'directory changed'):
                with snapshots.open_directory('third_party', parent=descriptor, expected=nested.stat()):
                    self.fail('A different directory inode was accepted')

    def test_import_replays_the_pinned_lineage_offline_without_older_packed_objects(self):
        from candidate import verify_tree

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            donor, cache, shared, private = (root / name for name in ('donor', 'cache', 'shared', 'private'))
            donor.mkdir()
            snapshot_git(donor, 'init', '-q')

            def commit(subject):
                snapshot_git(donor, 'add', '-A')
                snapshot_git(donor, '-c', 'user.name=Fixture', '-c', 'user.email=test@example.invalid',
                             'commit', '--no-gpg-sign', '-qm', subject)
                return snapshot_git(donor, 'rev-parse', 'HEAD').decode().strip()

            removed = donor / 'removed'
            removed.write_text('older unique blob')
            old = commit('outside the admitted lineage')
            old_blob = snapshot_git(donor, 'rev-parse', f'{old}:removed').decode().strip()
            removed.unlink()
            (donor / 'BUILD.gn').write_text('pinned base\n')
            base = commit('pin')
            (donor / 'BUILD.gn').write_text('patched content\n')
            head = commit('patch')
            patches = root / 'patches'
            patches.mkdir()
            (patches / 'series').write_text('fixture.patch\n')
            (patches / 'fixture.patch').write_bytes(snapshot_git(donor, 'format-patch', '-1', '--stdout'))
            subprocess.run(['git', 'clone', '-q', '--bare', str(donor), str(cache)], check=True)
            snapshot_git(cache, 'repack', '-ad')
            subprocess.run(['git', 'clone', '-q', '--shared', str(cache), str(shared)], check=True)
            copy_source(shared, private, lineages={shared: (base, patches)})
            cache.rename(root / 'unavailable-cache')
            self.assertEqual(snapshot_git(private, 'rev-parse', 'HEAD^').decode().strip(), base)
            self.assertEqual(verify_tree(private, base, patches),
                             snapshot_git(private, 'rev-parse', f'{head}^{{tree}}').decode().strip())
            listing = snapshot_git(private, 'cat-file', '--batch-check',
                                   input=f'{old}\n{old_blob}\n'.encode()).decode()
            self.assertEqual(listing.splitlines(), [f'{old} missing', f'{old_blob} missing'])
            self.assertFalse((private / '.git/objects/info/alternates').exists())

    def test_packaging_uses_the_build_owned_output_record(self):
        with tempfile.TemporaryDirectory() as directory:
            parent = Path(directory).resolve()
            parent.chmod(0o700)
            site = parent / 'site'
            site.mkdir()
            (site / ('.aegis-producer-site-' + 'a' * 32)).mkdir()
            output = site / 'src/out/AegisAndroid'
            job = parent / 'android-build-fixture'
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
