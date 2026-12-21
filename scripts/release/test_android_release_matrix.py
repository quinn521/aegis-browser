"""Android delivery matrix: plan, Play, archive, records, evidence, and publication."""
from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
from threading import Thread
from types import SimpleNamespace
import unittest
from unittest import mock
import zipfile


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(filename))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


plan = load('android_delivery_plan_matrix', 'android-delivery-plan.py')
receipt = load('android_delivery_receipt_matrix', 'android-delivery-receipt.py')
play = load('android_play_matrix', 'android-play.py')
archive = load('android_package_archive_matrix', 'android_package_archive.py')
records = load('android_product_delivery_matrix', 'android_product_delivery.py')
delivery = load('android_delivery_matrix', 'android-delivery.py')
status = load('android_status_matrix', 'android-status.py')
drafts = load('android_draft_verify_matrix', 'android-draft-verify.py')
verifier = load('verify_aab_matrix', 'verify-aab.py')
release = load('android_github_release_matrix', 'android-github-release.py')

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

SHA = 'a' * 40
TREE = 'b' * 40
VERSION = '7.2.0.339'
BUILD = '2007000339'
OLDER = ('6.1.0.266', '2006000266')


def simple(operation, product, version=VERSION, build=BUILD, **extra):
    inputs = {'operation': operation, 'product': product, 'version': version, 'build': build, **extra}
    return plan.normalize('workflow_dispatch', 'refs/heads/main', inputs, source_sha=SHA)


def full(operation, product, target, advanced, attempt='1'):
    return plan.normalize('workflow_dispatch', 'refs/heads/main',
                          {'operation': operation, 'product': product, 'target': target, 'advanced': advanced},
                          mode='full', source_sha=SHA, attempt=attempt)


def receipt_for(profile='release', package_run='41', state_run='41', draft=False):
    return receipt.encode(profile, VERSION, BUILD, package_run, state_run, '1', 'ab' * 32, draft=draft)


class PlanMatrix(unittest.TestCase):
    def test_simple_operation_and_product_matrix(self):
        rows = [
            ('仅打包 / Package', 'Alpha · 仅内测 / Internal only', 'package', 'alpha', 'artifacts', ''),
            ('Package', 'Beta', 'package', 'beta', 'artifacts', ''),
            ('打包并上传 / Package and upload', 'Alpha · 仅内测 / Internal only', 'package-upload', 'alpha', 'play-draft', 'internal'),
            ('Package and upload', 'Beta · 内外测 / Internal and external', 'package-upload', 'beta', 'play-draft', 'beta'),
            ('Package and upload', 'Release · 通用 / Universal', 'package-upload', 'release', 'play-draft', 'internal'),
            ('查询状态 / Status', 'Release', 'status-query', 'release', 'play-internal', ''),
            ('等待状态 / Wait', 'Alpha', 'status-wait', 'alpha', 'play-internal', ''),
            ('发布核对 / Release Wait', 'Release', 'status-release-wait', 'release', 'play-internal', ''),
            ('Release Wait', 'Release', 'status-release-wait', 'release', 'play-internal', ''),
            ('Status', 'Alpha', 'status-query', 'alpha', 'play-internal', ''),
        ]
        for operation, product, expected, profile, destination, track in rows:
            with self.subTest(operation=operation, product=product):
                value = simple(operation, product)
                self.assertEqual((value['operation'], value['profile'], value['destination'], value['track']),
                                 (expected, profile, destination, track))
                self.assertFalse(value['tag'])
                self.assertNotIn('\n', json.dumps(value))

    def test_three_component_version_uses_independent_code(self):
        package = simple('Package', 'Alpha', '0.8.0', '1')
        self.assertEqual((package['version'], package['build'], package['destination']),
                         ('0.8.0', '1', 'artifacts'))
        self.assertEqual(full('Package', 'Alpha', '0.8.0(1)', '{}'), package)
        self.assertEqual(simple('Package and upload', 'Alpha', '0.8.0', '1')['track'], 'internal')
        self.assertEqual(simple('Status', 'Alpha', '0.8.0', '1')['operation'], 'status-query')
        encoded = receipt.encode('alpha', '0.8.0', '1', 41, 41, 1, 'ab' * 32)
        self.assertEqual(receipt.decode(encoded)['version'], '0.8.0')
        self.assertEqual(full('Upload', 'Auto', encoded, '{}')['track'], 'internal')
        self.assertEqual(receipt.require_version_code('0.8.0', '2007000345'), 2007000345)
        with self.assertRaises(ValueError):
            receipt.require_version_code('0.8.0.1', '2')

    def test_both_released_coordinates_bind_version_code(self):
        for version, build in ((VERSION, BUILD), OLDER):
            with self.subTest(version=version):
                value = simple('仅打包 / Package', 'Release', version, build)
                self.assertEqual((value['version'], value['build']), (version, build))
                self.assertEqual(receipt.require_version_code(version, build) % 10000, int(version.rsplit('.', 1)[1]))

    def test_simple_rejections(self):
        rejected = [
            dict(operation='打包并上传 / Package and upload', product='Release', build='2007000340'),
            dict(operation='仅打包 / Package', product='自动 / Auto'),
            dict(operation='Package and upload', product='Release', approved_source_sha='b' * 40),
            dict(operation='Status', product='Release', version='7.02.0', build='339'),
        ]
        for inputs in rejected:
            with self.subTest(inputs=inputs):
                with self.assertRaises(ValueError):
                    simple(**inputs)
        with self.assertRaises(ValueError):
            plan.normalize('workflow_dispatch', 'refs/heads/main',
                           {'operation': '打包并上传 / Package and upload', 'product': 'Release',
                            'version': VERSION, 'build': BUILD}, attempt='2', source_sha=SHA)
        with self.assertRaises(ValueError):
            plan.normalize('push', 'refs/heads/main',
                           {'operation': 'Status', 'product': 'Alpha', 'version': VERSION, 'build': BUILD})

    def test_full_track_fraction_and_submit_matrix(self):
        pinned = receipt_for('beta')
        beta_internal = full('完整模式 / Full', '自动 / Auto', pinned,
                             '{"operation":"upload","track":"internal"}')
        self.assertEqual((beta_internal['operation'], beta_internal['track'], beta_internal['destination']),
                         ('upload', 'internal', 'play-draft'))
        uploaded = receipt_for('beta', '41', '43', draft=True)
        beta_track = full('完整模式 / Full', 'Beta', uploaded, '{"operation":"distribute","track":"beta","userFraction":"0.1"}')
        self.assertEqual((beta_track['destination'], beta_track['user_fraction']), ('play-beta', '0.1'))
        full_track = full('Full', 'Beta', uploaded, '{"operation":"distribute","track":"beta"}')
        self.assertEqual((full_track['destination'], full_track['user_fraction']), ('play-beta', ''))
        for fraction in ('0.1', '0.001', '0.0001'):
            with self.subTest(fraction=fraction):
                value = full('完整模式 / Full', 'Auto', uploaded,
                             json.dumps({'operation': 'distribute', 'track': 'internal', 'userFraction': fraction}))
                self.assertEqual(value['user_fraction'], fraction)
        for fraction in ('0.10', '1', '0.1000', '0'):
            with self.subTest(fraction=fraction):
                with self.assertRaises(ValueError):
                    full('完整模式 / Full', 'Auto', uploaded,
                         json.dumps({'operation': 'distribute', 'track': 'internal', 'userFraction': fraction}))
        alpha = receipt_for('alpha')
        with self.assertRaises(ValueError):
            full('完整模式 / Full', 'Auto', alpha, '{"operation":"upload","track":"beta"}')
        released = receipt_for()
        for track in ('internal', 'beta'):
            value = full('完整模式 / Full', 'Auto', released, json.dumps({'operation': 'upload', 'track': track}))
            self.assertEqual(value['track'], track)
        with self.assertRaises(ValueError):
            full('完整模式 / Full', 'Auto', released, '{"operation":"upload","track":"production"}')
        release_draft = receipt_for('release', '41', '43', draft=True)
        submitted = full('完整模式 / Full', 'Release', release_draft, '{"operation":"submit","track":"production"}')
        self.assertEqual(submitted['destination'], 'play-production')
        with self.assertRaises(ValueError):
            full('完整模式 / Full', 'Auto', uploaded, '{"operation":"submit","track":"production"}')
        with self.assertRaisesRegex(ValueError, 'successful Play upload'):
            full('完整模式 / Full', 'Auto', released, '{"operation":"submit","track":"production"}')
        with self.assertRaisesRegex(ValueError, 'successful Play upload'):
            full('完整模式 / Full', 'Beta', pinned, '{"operation":"distribute","track":"beta","userFraction":"0.1"}')
        drafted = full('仅打包 / Package', 'Release', f'{VERSION}({BUILD})', '{}')
        self.assertEqual(drafted['destination'], 'artifacts')
        candidate = full('完整模式 / Full', 'Release', f'{VERSION}({BUILD})', '{"operation":"draft"}')
        self.assertEqual(candidate['tag'], f'candidate/android/{VERSION}-release.{BUILD}')
        with self.assertRaises(ValueError):
            full('完整模式 / Full', 'Auto', f'{VERSION}({BUILD})', '{"operation":"package"}')
        with self.assertRaises(ValueError):
            full('完整模式 / Full', 'Release', f'{VERSION}({BUILD})', '{"operation":"package-upload"}')
        with self.assertRaises(ValueError):
            full('仅打包 / Package', 'Release', f'{VERSION}({BUILD})', '{}', attempt='2')

    def test_receipt_forms_and_entrypoint_json(self):
        same = receipt.decode(receipt_for())
        self.assertEqual(same['upload_run_id'], '')
        drafted = receipt.decode(receipt_for(draft=True))
        self.assertEqual(drafted['upload_run_id'], '41')
        with self.assertRaises(ValueError):
            receipt.decode('aegis-android-v2:release:7.2.0.339:2007000339:41:40:1:' + 'ab' * 32 + ':draft')
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / 'github.output'
            output.write_text('')
            environment = {'ANDROID_DELIVERY_INPUTS': '{"operation":"Status","version":"7.2.0.339","build":"2007000339","product":"Release"}',
                           'GITHUB_EVENT_NAME': 'workflow_dispatch', 'GITHUB_REF': 'refs/heads/main',
                           'GITHUB_SHA': SHA, 'GITHUB_OUTPUT': str(output), 'ANDROID_DELIVERY_MODE': 'simple',
                           'GITHUB_RUN_ATTEMPT': '1'}
            previous = os.environ.copy()
            os.environ.update(environment)
            try:
                plan.main()
            finally:
                os.environ.clear()
                os.environ.update(previous)
            self.assertIn('"operation":"status-query"', output.read_text())
            output.write_text('')
            environment['ANDROID_DELIVERY_INPUTS'] = '{"operation":"Status","operation":"Wait"}'
            previous = os.environ.copy()
            os.environ.update(environment)
            try:
                with self.assertRaises(ValueError):
                    plan.main()
            finally:
                os.environ.clear()
                os.environ.update(previous)
            self.assertEqual(output.read_text(), '')


class PlayMatrix(unittest.TestCase):
    def test_generated_apk_identity_and_rejections(self):
        empty = play.interpret_generated_apks({'generatedApks': []}, 2007000339)
        self.assertEqual(empty['processingState'], 'PROCESSING')
        processing = play.interpret_generated_apks({'generatedApks': [{'certificateSha256Hash': 'key-1', 'generatedSplitApks': [{}]}]}, 2007000339)
        self.assertEqual(processing['uploadState'], 'PROCESSING')
        valid = play.interpret_generated_apks({'generatedApks': [{
            'certificateSha256Hash': 'key-1',
            'generatedUniversalApk': {'downloadId': 'u'},
            'generatedAssetPackSlices': [{'downloadId': 'pack'}],
            'generatedStandaloneApks': [{'downloadId': 'u'}],
        }]}, 2007000339)
        identity = play.canonical({'downloadIds': ['pack', 'u'], 'packageName': play.APPLICATION_ID, 'versionCode': 2007000339})
        self.assertEqual(valid['buildIdentitySha256'], __import__('hashlib').sha256(identity.encode()).hexdigest())
        with self.assertRaises(ValueError):
            play.interpret_generated_apks({'generatedApks': [None]}, 2007000339)
        with self.assertRaises(ValueError):
            play.draft_intent(VERSION, BUILD, 'release', 'ab' * 32, 'production')

    def test_transport_guards_and_token(self):
        calls = []

        def transport(method, url, body, headers):
            calls.append((method, url, body))
            if url.endswith('/generatedApks/2007000339'):
                return 302, {}, b''
            return 200, {}, b'{"access_token":"tok"}'

        with self.assertRaises(ValueError):
            play.Play(transport, 'token').status(2007000339)
        self.assertEqual(calls[0][0], 'GET')
        self.assertTrue(calls[0][1].endswith('/generatedApks/2007000339'))
        signer_calls = []
        token = play.access_token({'client_email': 'bot@aegis.gserviceaccount.com', 'private_key': 'PRIVATE KEY\n'},
                                  lambda *args: (200, {}, b'{"access_token":"tok"}'), 1_700_000_000,
                                  lambda unsigned, key: signer_calls.append(unsigned) or 'c2ln')
        self.assertEqual(token, 'tok')
        self.assertEqual(len(signer_calls), 1)
        with self.assertRaises(ValueError):
            play.access_token({'client_email': 'bot@example.com', 'private_key': 'PRIVATE KEY'},
                              lambda *args: (_ for _ in ()).throw(AssertionError('network')), 1, lambda *_: 'x')

    def test_real_transport_returns_redirect_without_following_it(self):
        requests = []

        class Redirect(BaseHTTPRequestHandler):
            def do_GET(self):
                requests.append(self.path)
                if self.path == '/source':
                    self.send_response(302)
                    self.send_header('Location', '/redirected')
                else:
                    self.send_response(200)
                self.end_headers()

            def log_message(self, *args):
                pass

        with HTTPServer(('127.0.0.1', 0), Redirect) as server:
            worker = Thread(target=server.serve_forever)
            worker.start()
            try:
                url = f'http://127.0.0.1:{server.server_port}/source'
                with mock.patch.dict('os.environ', {'no_proxy': '127.0.0.1'}):
                    status, headers, _ = play.urllib_transport('GET', url, None, {'Authorization': 'Bearer fixture'})
            finally:
                server.shutdown()
                worker.join()
        self.assertEqual((status, headers['Location']), (302, '/redirected'))
        self.assertEqual(requests, ['/source'])


class ArchiveAndRecordMatrix(unittest.TestCase):
    def test_unsafe_members_and_record_replay(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            aab = root / 'app.aab'
            with zipfile.ZipFile(aab, 'w') as zipped:
                zipped.writestr('base/manifest/AndroidManifest.xml', b'not a bundle')
            with self.assertRaises(ValueError):
                archive.assert_aab(aab)
            symbols = root / 'symbols.zip'
            with zipfile.ZipFile(symbols, 'w') as zipped:
                zipped.writestr('README', b'no native code')
            with self.assertRaises(ValueError):
                archive.assert_symbols(symbols)
            bad = root / 'bad.zip'
            with zipfile.ZipFile(bad, 'w') as zipped:
                zipped.writestr('../escape.so', b'ELF')
            with self.assertRaises(ValueError):
                archive.extract_flat(bad, root / 'out')

        class Memory:
            def __init__(self):
                self.refs, self.commits = {}, {}

            def request(self, path, payload=None, missing=False):
                if path == '':
                    return {'id': 1348409663}
                if path == records.LEGACY_REFS:
                    return []
                if path == 'git/commits' and payload is not None:
                    digest = __import__('hashlib').sha1(payload['message'].encode()).hexdigest()
                    self.commits[digest] = payload
                    return {'sha': digest}
                if path == 'git/refs' and payload is not None:
                    key = payload['ref'].removeprefix('refs/')
                    self.refs[key] = {'ref': payload['ref'], 'object': {'type': 'commit', 'sha': payload['sha']}}
                    return self.refs[key]
                if path.startswith('git/ref/') and payload is None:
                    found = self.refs.get(path.removeprefix('git/ref/'))
                    return None if found is None and missing else found
                if path.startswith('git/commits/'):
                    digest = path.rsplit('/', 1)[1]
                    body = self.commits[digest]
                    return {'sha': digest, 'parents': [], 'tree': {'sha': body['tree']}, 'message': body['message']}
                raise AssertionError(path)

        api = Memory()
        store = records.Records(api, 1348409663, archive.APPLICATION_ID)
        with self.assertRaises(ValueError):
            records.Records(api, 1, archive.APPLICATION_ID)
        key = records.allocation(archive.APPLICATION_ID, VERSION, BUILD)
        self.assertEqual(key, records.allocation(archive.APPLICATION_ID, '7.3.0.339', BUILD))
        self.assertNotEqual(key, records.allocation(archive.APPLICATION_ID, VERSION, '2008000339'))
        payload = {'version': VERSION, 'build': BUILD}
        store.create('package', key, payload)
        with self.assertRaises(ValueError):
            store.create('package', key, {'version': VERSION})
        commit = next(iter(api.commits.values()))
        commit['message'] = commit['message'].replace('{', '{ ', 1)
        with self.assertRaises(ValueError):
            store.read('package', key)


def sealed_package(root):
    aab = root / 'app.aab'
    symbols = root / 'symbols.zip'
    with zipfile.ZipFile(aab, 'w') as zipped:
        zipped.writestr('BundleConfig.pb', b'bundle')
    with zipfile.ZipFile(symbols, 'w') as zipped:
        zipped.writestr('libchrome.so', b'ELF')
    names = archive.asset_names(VERSION, BUILD)
    manifest = {'schema': 'aegis-android-manifest-v1', 'repository': archive.REPOSITORY, 'platform': 'android',
                'applicationId': archive.APPLICATION_ID, 'profile': 'release', 'version': VERSION, 'build': BUILD,
                'source': {'sha': SHA, 'tree': TREE, 'dirty': False}, 'details': {'certificateSha256': 'cd' * 32},
                'assets': [{'name': names[0], 'size': aab.stat().st_size, 'sha256': archive.sha256(aab)},
                           {'name': names[1], 'size': symbols.stat().st_size, 'sha256': archive.sha256(symbols)}]}
    digest, origin = archive.seal(root / 'sealed', manifest,
                                  {'repository': archive.REPOSITORY, 'runId': 41, 'attempt': 1, 'sourceSha': SHA,
                                   'sourceTree': TREE, 'runIdLocal': 'android-gh-41-1'},
                                  {'schema': 'aegis-android-signature-v1', 'certificateSha256': 'cd' * 32,
                                   'artifactSha256': archive.sha256(aab)},
                                  {names[0]: aab, names[1]: symbols})
    return root / 'sealed', digest, origin


class PrivateSnapshotDelivery(unittest.TestCase):
    def test_linux_filesystem_uuid_is_bound_to_the_mounted_block_device(self):
        device = os.makedev(7, 31)
        source = '/dev/loop31'
        value = '136B336B-609E-4D83-8CC1-AD53D21F234F'
        mount = {'maj:min': '7:31', 'source': source, 'uuid': value}
        signer = delivery.signer_inputs

        def findmnt(*rows):
            return subprocess.CompletedProcess([], 0, json.dumps({'filesystems': list(rows)}))

        with (mock.patch.object(Path, 'stat', autospec=True,
                                return_value=SimpleNamespace(st_mode=stat.S_IFBLK, st_rdev=device)) as backing,
              mock.patch.object(signer.subprocess, 'run', return_value=findmnt(mount)) as queried):
            for path in (Path('/mnt/original/site'), Path('/mnt/bind alias/site')):
                self.assertEqual(signer.linux_filesystem_uuid(path, device).hex, value.lower().replace('-', ''))
                queried.assert_called_with(['/usr/bin/findmnt', '--kernel', '--list', '--json', '--nofsroot',
                                            '--target', str(path), '--output', 'MAJ:MIN,SOURCE,UUID'],
                                           check=True, capture_output=True, text=True, timeout=10, env={'LC_ALL': 'C'})
                backing.assert_called_with(Path(source))
            for rows in (({**mount, 'uuid': None},), ({**mount, 'maj:min': '7:32'},), (mount, mount)):
                queried.return_value = findmnt(*rows)
                with self.subTest(rows=rows), self.assertRaisesRegex(ValueError, 'mounted block filesystem'):
                    signer.linux_filesystem_uuid(path, device)
            queried.return_value = findmnt(mount)
            backing.return_value = SimpleNamespace(st_mode=stat.S_IFBLK, st_rdev=os.makedev(7, 32))
            with self.assertRaisesRegex(ValueError, 'mounted block filesystem'):
                signer.linux_filesystem_uuid(path, device)

    def prepare_apk_product(self, product, source, git_env):
        # Match package-android-guards_test.sh: replay both patch series from
        # independent Git repositories and bind the APK to a clean product tree.
        def git(repository, *args):
            return subprocess.check_output(
                ['git', '-C', str(repository), '-c', 'user.name=Fixture',
                 '-c', 'user.email=fixture@example.invalid', *args], env=git_env, text=True)

        def patch_repository(repository, patches, *, v8_base=None):
            git(repository, 'init', '-q', '--template=', '--object-format=sha1')
            if v8_base is not None:
                (repository / '.gitignore').write_text('/out/\n/buildtools/\n/third_party/\n')
                git(repository, 'add', '.gitignore')
                git(repository, 'update-index', '--add', '--cacheinfo', f'160000,{v8_base},v8')
            (repository / 'input').write_text('base\n')
            git(repository, 'add', 'input')
            git(repository, 'commit', '-qm', 'Fixture pin')
            base = git(repository, 'rev-parse', 'HEAD').strip()
            (repository / 'input').write_text('patched\n')
            git(repository, 'commit', '-qam', 'Fixture patch')
            patches.mkdir(parents=True, exist_ok=True)
            (patches / '0001.patch').write_text(git(repository, 'format-patch', '-1', '--stdout'))
            (patches / 'series').write_text('0001.patch\n')
            return base

        browser = product / 'apps/browser'
        for directory in (product, browser.parent, browser):
            directory.mkdir(mode=0o755)
        inputs = ('CHROMIUM_VERSION', 'args/aegis-android.gn', 'scripts/android-build-profile.sh',
                  'scripts/build-android.sh', 'scripts/common.sh', 'scripts/release-contract.py',
                  'scripts/macos_sparkle.py', 'scripts/android_version.py',
                  'scripts/verify-build-source.py', 'scripts/ci/android_apk.py',
                  'scripts/ci/android_build_snapshot.py', 'scripts/ci/android_cipd.py',
                  'scripts/ci/candidate.py')
        for name in inputs:
            target = browser / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(delivery.ROOT / 'apps/browser' / name, target)
        (browser / 'scripts/build-android-access-core.sh').write_text('test -d "$2"\n')
        (browser / 'scripts/build-android-torrent.sh').write_text('exit 0\n')
        (browser / 'scripts/verify-file-viewer-resources.py').write_text('import sys\nsys.exit(0)\n')
        v8 = source / 'v8'
        v8.mkdir(mode=0o755)
        patches = browser / 'patches-android'
        v8_base = patch_repository(v8, patches / 'v8')
        chromium_base = patch_repository(source, patches, v8_base=v8_base)
        (browser / 'ci-pins').mkdir()
        (browser / 'ci-pins/android.json').write_text(json.dumps({
            'version': (browser / 'CHROMIUM_VERSION').read_text().strip(),
            'commit': chromium_base, 'patchDirectory': patches.name}))
        marker = browser / '.chromium-root'
        marker.write_text(f'{source.parent}\n')
        marker.chmod(0o644)
        git(product, 'init', '-q', '--template=', '--object-format=sha1')
        git(product, 'add', 'apps')
        git(product, 'commit', '-qm', 'Fixture product inputs')

    def test_single_account_compile_and_consumers_use_the_existing_checkout(self):
        for route in ('actions', 'operator-vm'):
            with self.subTest(route=route), tempfile.TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                site, depot, shared = root / 'site', root / 'depot', root / 'shared'
                product = root / 'product'
                source = site / 'src'
                out = source / 'out/AegisAndroidDelivery-41-1'
                git_env = {'HOME': str(root), 'TMPDIR': str(root), 'PATH': os.environ['PATH'],
                           'LC_ALL': 'C', 'LANG': 'C', 'PYTHONUTF8': '1',
                           'GIT_CONFIG_GLOBAL': os.devnull,
                           'GIT_CONFIG_NOSYSTEM': '1', 'GIT_ATTR_NOSYSTEM': '1'}
                for path in (site, source, out.parent):
                    path.mkdir(mode=0o755)
                self.prepare_apk_product(product, source, git_env)
                (site / '.aegis-cipd.lock').touch(mode=0o644)
                depot.mkdir()
                shared.mkdir()
                (site / '.gclient').write_text("target_os = ['android']\n")
                tool = site / delivery.build_snapshots.BUNDLETOOL_JAR
                tool.parent.mkdir(parents=True)
                for parent in tool.parents:
                    if not parent.is_relative_to(source):
                        break
                    parent.chmod(0o755)
                tool.write_bytes(b'fixture bundletool')
                tool.chmod(0o644)
                distribution = root / 'synthetic.aab'
                with zipfile.ZipFile(distribution, 'x') as bundle:
                    bundle.writestr('BundleConfig.pb', b'legacy producer')
                tools = {
                    depot / 'uname': 'if [[ "$1" == "-s" ]]; then echo Linux; else echo x86_64; fi',
                    depot / 'python3': (
                        'if [[ "$1" == */verify-build-source.py ]]; then '
                        'printf "source\n" >> "$TEST_EVENTS"; fi\n'
                        'exec "$TEST_PYTHON" -B "$@"'),
                    source / 'buildtools/linux64/gn': (
                        'if [[ "$1" == args ]]; then\n'
                        '  "$TEST_PYTHON" - "$2/args.gn" <<\'PY\'\n'
                        'import json, pathlib, sys\n'
                        'values = {"aegis_android_internal_access_options": "false", "host_cpu": \'"x64"\',\n'
                        '          "target_os": \'"android"\', "target_cpu": \'"arm64"\'}\n'
                        'for line in pathlib.Path(sys.argv[1]).read_text().splitlines():\n'
                        '    name, _, value = line.partition(" = ")\n'
                        '    if name in ("aegis_android_access_product_channel", "android_channel",\n'
                        '                "chrome_public_manifest_package"): values[name] = value\n'
                        'print(json.dumps([{"name": k, "default": {"value": v}} for k, v in values.items()]))\n'
                        'PY\n'
                        '  exit 0\n'
                        'fi\n'
                        '[[ "$#" == 4 && "$1" == gen && "$3" == --args=* && "$4" == --fail-on-unused-args ]]\n'
                        'printf "%s\n" "${3#--args=}" > "$2/args.gn"\n'
                        'printf "# fixture graph\n" > "$2/build.ninja"\n'
                        'printf "gn\n" >> "$TEST_EVENTS"'),
                    depot / 'autoninja': (
                        '[[ "$#" == 3 && "$1" == -C ]]\n'
                        'grep -qx "# fixture graph" "$2/build.ninja"\n'
                        'printf "%s\n" "$3" >> "$TEST_EVENTS"\nmkdir -p "$2/apks"\n'
                        'case "$3" in\n'
                        '  chrome_public_apk) printf "apk fixture\n" > "$2/apks/ChromePublic.apk" ;;\n'
                        '  chrome_public_bundle) cp "$TEST_BUNDLE" "$2/apks/ChromePublic.aab" ;;\n'
                        '  *) exit 2 ;;\n'
                        'esac'),
                }
                for path, command in tools.items():
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text('#!/bin/bash\nset -eu\n' + command + '\n')
                    path.chmod(0o700)
                workflow_output = root / 'job-output'
                events = root / 'events'
                identity = {'sha': SHA, 'tree': TREE, 'version': '0.8.0', 'build': '1'}
                package = simple('Package', 'Alpha', '0.8.0', '1', signing_route=route,
                                 **({'expected_source_sha': SHA} if route == 'operator-vm' else {}))
                env = {**git_env, 'CHROMIUM_ROOT': str(site), 'AEGIS_ANDROID_DELIVERY_SITE': str(site),
                       'DEPOT_TOOLS_DIR': str(depot),
                       'PATH': str(depot) + os.pathsep + git_env['PATH'], 'TEST_EVENTS': str(events),
                       'TEST_PYTHON': sys.executable, 'TEST_BUNDLE': str(distribution),
                       'AEGIS_ANDROID_PRIVATE_BUILD_ROOT': str(root / 'unused'),
                       'AEGIS_ANDROID_MIN_FREE_GB': '0', 'GITHUB_RUN_ID': '41', 'GITHUB_RUN_ATTEMPT': '1',
                       'GITHUB_SHA': SHA, 'RUNNER_NAME': 'fixture', 'AEGIS_ANDROID_RELEASE_RUNNER_NAME': 'fixture',
                       'AEGIS_ANDROID_CERT_SHA256': 'cd' * 32, 'AEGIS_ANDROID_KEYSTORE': str(root / 'fixture-key')}
                if route == 'operator-vm':
                    env['AEGIS_ANDROID_HANDOFF_ROOT'] = str(shared)
                    env['AEGIS_ANDROID_PACKAGE_ADMISSION'] = json.dumps({
                        'source': {'sha': SHA, 'tree': TREE}, 'runId': 41, 'attempt': 1,
                        'profile': 'alpha', 'version': '0.8.0', 'build': '1'})
                compiler = product / 'apps/browser/scripts/build-android.sh'
                site_lock = delivery.site_locks.chromium_site_lock

                @contextmanager
                def rotate_before_admission(path, **kwargs):
                    with site_lock(path, **kwargs) as fd:
                        previous = source.rename(site / 'previous-src')
                        source.mkdir(mode=0o755)
                        try:
                            yield fd
                        finally:
                            source.rmdir()
                            previous.rename(source)

                with (mock.patch.dict(os.environ, env, clear=True),
                      mock.patch.object(delivery, 'ROOT', product),
                      mock.patch.object(delivery, 'source_identity', return_value=identity),
                      mock.patch.object(delivery.signer_inputs, 'require_handoff_mount', return_value=['fixture', '/'])):
                    tree = delivery.chromium_trees(site)
                    other = root / 'other-checkout'
                    other.mkdir(mode=0o755)
                    (other / 'src').mkdir(mode=0o755)
                    for settings, error in (
                            ({'AEGIS_ANDROID_DELIVERY_SITE': ''}, 'requires AEGIS_ANDROID_DELIVERY_SITE'),
                            ({'CHROMIUM_ROOT': str(other)}, 'differs from the configured site and active source')):
                        with mock.patch.dict(os.environ, settings), self.assertRaisesRegex(ValueError, error):
                            delivery.compile_bundle(package, outputs=workflow_output)
                        self.assertFalse((other / '.aegis-cipd.lock').exists())
                        self.assertFalse((other / 'src/out').exists())
                        self.assertFalse(workflow_output.exists() or events.exists())
                        self.assertEqual(list(out.parent.iterdir()), [])
                        self.assertEqual(list(shared.iterdir()), [])
                    other_lock = other / '.aegis-cipd.lock'
                    other_lock.touch(mode=0o644)
                    with (mock.patch.dict(os.environ, {'CHROMIUM_ROOT': str(other)}),
                          self.assertRaisesRegex(ValueError, 'differs from the configured site and active source')):
                        delivery.compile_bundle(package, outputs=workflow_output)
                    self.assertEqual(list((other / 'src').iterdir()), [])
                    self.assertFalse(workflow_output.exists() or events.exists())
                    self.assertEqual(list(shared.iterdir()), [])
                    with (mock.patch.object(delivery.site_locks, 'chromium_site_lock', side_effect=rotate_before_admission),
                          self.assertRaisesRegex(ValueError, 'differs from the configured site and active source')):
                        delivery.compile_bundle(package, outputs=workflow_output)
                    self.assertFalse(workflow_output.exists() or events.exists())
                    self.assertEqual(list(out.parent.iterdir()), [])
                    self.assertEqual(list(shared.iterdir()), [])
                    coordination = site / (delivery.site_locks.COORDINATION_PREFIX + 'a' * 32)
                    coordination.mkdir(mode=0o755)
                    with self.assertRaisesRegex(ValueError, 'original private Android site coordination'):
                        delivery.compile_bundle(package, outputs=workflow_output)
                    self.assertEqual(list(out.parent.iterdir()), [])
                    self.assertFalse(workflow_output.exists() or events.exists())
                    self.assertEqual(list(shared.iterdir()), [])
                    failed = subprocess.run(['bash', str(compiler)], capture_output=True, text=True,
                                            encoding='utf-8', errors='replace')
                    self.assertNotEqual(failed.returncode, 0)
                    self.assertIn('original private Android site coordination', failed.stderr)
                    self.assertEqual(list(out.parent.iterdir()), [])
                    self.assertFalse(events.exists())

                    coordination.rmdir()
                    compiled = subprocess.run(['bash', str(compiler)], capture_output=True, text=True,
                                              encoding='utf-8', errors='replace')
                    self.assertEqual(compiled.returncode, 0, compiled.stdout + compiled.stderr)
                    apk_out = source / 'out/AegisAndroid'
                    apk_receipt = json.loads((apk_out / '.aegis-apk-build.json').read_text())
                    self.assertEqual(apk_receipt['state'], 'built')
                    self.assertEqual(apk_receipt['source']['chromiumTree'], tree['chromium'])
                    self.assertEqual(apk_receipt['source']['v8Tree'], tree['v8'])
                    apk_files = ('args.gn', 'build.ninja', 'apks/ChromePublic.apk')
                    self.assertEqual(apk_receipt['sha256'], {name: archive.sha256(apk_out / name) for name in apk_files})
                    for name in apk_files:
                        self.assertEqual(stat.S_IMODE((apk_out / name).stat().st_mode), 0o644, name)
                    handoff = delivery.compile_bundle(package, outputs=workflow_output)
                    self.assertEqual(events.read_text().splitlines(),
                                     ['source', 'gn', 'chrome_public_apk', 'source', 'gn', 'chrome_public_bundle', 'source'])
                    self.assertEqual(handoff['sha256']['unsigned.aab'], archive.sha256(distribution))
                    outputs = dict(line.split('=', 1) for line in workflow_output.read_text().splitlines())
                    self.assertEqual(json.loads(outputs['handoff']), handoff)
                    self.assertFalse((root / 'unused').exists())
                    if route == 'operator-vm':
                        self.assertEqual(handoff['trees'], tree)
                        self.assertNotIn('localBuild', handoff)
                        self.assertEqual((shared / '41-1/unsigned.aab').read_bytes(), distribution.read_bytes())
                        self.assertIsNone(delivery.published_reservation(site, 41))
                    else:
                        proof = handoff['localBuild']
                        reservation = delivery.published_reservation(site, 41)
                        checkout = {}
                        for role, path in (('site', site), ('src', source), ('outputParent', out.parent)):
                            with delivery.signer_inputs.open_directory(path) as fd:
                                checkout[role] = {'filesystemUuid': delivery.signer_inputs.filesystem_uuid(path, fd),
                                                  'inode': path.stat().st_ino}
                        self.assertEqual(proof, {'siteId': outputs['producer_site'], 'trees': tree,
                                                 'siteIdentity': checkout,
                                                 'reservationNonce': reservation.name.rsplit('-', 1)[1],
                                                 'bundletoolSha256': archive.sha256(tool)})
                        self.check_single_account_package(root, site, out, package, handoff, reservation)

    def check_single_account_package(self, root, site, out, package, handoff, reservation):
        store = DeliveryCommandMatrix()._store()
        run = evidence()['package_run']
        job = run['jobs'][0]
        job.update(runner_id=1, runner_name='fixture')
        run['jobs'].append({**job, 'id': 12, 'name': 'delivery / compile'})
        sealed_file = root / 'historical/package.zip'
        proof = handoff['localBuild']
        tool = site / delivery.build_snapshots.BUNDLETOOL_JAR
        other = root / 'other-site'
        shutil.copytree(site, other)
        marker = site / ('.aegis-producer-site-' + proof['siteId'])
        original_source = site / 'src'
        filesystem_uuid = delivery.signer_inputs.filesystem_uuid

        @contextmanager
        def replace_source():
            displaced = original_source.rename(site / 'previous-src')
            try:
                shutil.copytree(displaced, original_source)
                yield
            finally:
                shutil.rmtree(original_source)
                displaced.rename(original_source)

        def verify_manifest(jar, aab, build, version):
            self.assertEqual((build, version), ('1', '0.8.0'))
            self.assertEqual(jar.read_bytes(), b'fixture bundletool')
            self.assertFalse(jar.is_relative_to(site))
            self.assertEqual(stat.S_IMODE(jar.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(jar.parent.stat().st_mode), 0o700)
            self.assertTrue(aab.is_file())

        def download(run_id, artifact_id, target, *, expected_digest):
            self.assertEqual((run_id, artifact_id, expected_digest), (41, 70, 'sha256:' + archive.sha256(sealed_file)))
            shutil.copyfile(sealed_file, target)

        def reject_drift(consume):
            with (mock.patch.dict(os.environ, {'AEGIS_ANDROID_DELIVERY_SITE': ''}),
                  self.assertRaisesRegex(ValueError, 'requires AEGIS_ANDROID_DELIVERY_SITE')):
                consume()
            with (mock.patch.dict(os.environ, {'CHROMIUM_ROOT': str(other)}),
                  self.assertRaisesRegex(ValueError, 'differs from the configured site and active source')):
                consume()
            with (mock.patch.dict(os.environ, {'CHROMIUM_ROOT': str(other), 'AEGIS_ANDROID_DELIVERY_SITE': str(other)}),
                  self.assertRaisesRegex(ValueError, 'differs from the original site and active source')):
                consume()
            with replace_source(), self.assertRaisesRegex(ValueError, 'differs from the original site and active source'):
                consume()
            for selected, error in ((site, 'differs from the original site and active source'),
                                    (original_source, 'differs from the original site and active source'),
                                    (out.parent, 'Use the registered producer output mount')):
                def replaced_volume(path, fd):
                    observed = filesystem_uuid(path, fd)
                    if path == selected:
                        return ('0' if observed[0] != '0' else '1') + observed[1:]
                    return observed

                with (self.subTest(other_volume=selected.name),
                      mock.patch.object(delivery.signer_inputs, 'filesystem_uuid', side_effect=replaced_volume),
                      self.assertRaisesRegex(ValueError, error)):
                    consume()
            changed = marker.rename(marker.with_name('.aegis-producer-site-' + 'f' * 32))
            with (ExitStack() as restore,
                  self.assertRaisesRegex(ValueError, 'original Android producer site')):
                restore.callback(changed.rename, marker)
                consume()
            with (mock.patch.object(delivery, 'chromium_trees', return_value={**proof['trees'], 'v8': 'e' * 40}),
                  self.assertRaisesRegex(ValueError, 'compile handoff source trees differ')):
                consume()
            replacement = reservation.with_name(reservation.name[:-32] + 'e' * 32)
            volume, = delivery.volume_bindings(reservation, out, None)
            replacement_volume, = delivery.volume_bindings(replacement, out, None)
            with ExitStack() as restore:
                reservation.rename(replacement)
                restore.callback(replacement.rename, reservation)
                volume.rename(replacement_volume)
                restore.callback(replacement_volume.rename, volume)
                with self.assertRaisesRegex(ValueError, 'original Android producer reservation'):
                    consume()
            with ExitStack() as restore:
                restore.callback(tool.write_bytes, tool.read_bytes())
                tool.write_bytes(b'different bundletool bytes')
                with self.assertRaisesRegex(ValueError, 'bundletool differs from the compile handoff digest'):
                    consume()

        with (mock.patch.object(delivery, 'ROOT', root),
              mock.patch.object(delivery, 'require_package_runner', return_value=(1, 1)),
              mock.patch.object(delivery, 'sign_bundle',
                                side_effect=lambda _key, src, dst, *_: shutil.copyfile(src, dst)) as sign,
              mock.patch.object(delivery, 'verify_manifest_with_jar', side_effect=verify_manifest) as manifest,
              mock.patch.object(delivery.verifier, 'certificate_sha256', return_value='cd' * 32),
              mock.patch.object(delivery.release, '_assert_current_release_source'),
              mock.patch.object(delivery.release, '_store', return_value=store),
              mock.patch.object(delivery.release, '_get_run', return_value=run),
              mock.patch.object(delivery.release, '_get_jobs', return_value=run['jobs']),
              mock.patch.object(delivery.release, 'download_package_artifact', side_effect=download)):
            historical = {key: value for key, value in handoff.items() if key != 'localBuild'}
            with self.assertRaisesRegex(ValueError, 'Missing or invalid Android local compile handoff evidence'):
                delivery.sign_and_seal(package, {**historical, 'trees': proof['trees']})
            old_proof = {key: value for key, value in proof.items() if key != 'siteIdentity'}
            with self.assertRaisesRegex(ValueError, 'Missing or invalid Android local compile handoff evidence'):
                delivery.sign_and_seal(package, {**handoff, 'localBuild': old_proof})
            incomplete = {**proof, 'siteIdentity': {**proof['siteIdentity'], 'src': {'inode': original_source.stat().st_ino}}}
            with self.assertRaisesRegex(ValueError, 'Missing or invalid Android local compile handoff evidence'):
                delivery.sign_and_seal(package, {**handoff, 'localBuild': incomplete})
            legacy_identity = [[path.stat().st_dev, path.stat().st_ino] for path in (site, original_source)]
            legacy = {**proof, 'siteIdentity': legacy_identity}
            stale = {**legacy, 'siteIdentity': [[device + 1, inode] for device, inode in legacy_identity]}
            with self.assertRaisesRegex(ValueError, 'Legacy Android compile handoff has no filesystem UUID proof'):
                delivery.sign_and_seal(package, {**handoff, 'localBuild': stale})
            reject_drift(lambda: delivery.sign_and_seal(package, handoff))
            sign.assert_not_called()
            manifest.assert_not_called()

            sealed_file.parent.mkdir()
            old_pending = delivery.seal_package(package, handoff['source'],
                                                delivery.producer_files(out, 'alpha')['unsigned.aab'],
                                                None, 'cd' * 32, 41, local_build=old_proof, output=sealed_file.parent)
            old_digest = archive.sha256(sealed_file)
            with mock.patch.dict(os.environ, {'AEGIS_ANDROID_PACKAGE_ARTIFACT_ID': '70',
                                              'AEGIS_ANDROID_PACKAGE_ARTIFACT_DIGEST': old_digest}):
                with self.assertRaisesRegex(ValueError, 'Missing or invalid Android local compile handoff evidence'):
                    delivery.register_uploaded_package(package, store)
                historical_store = DeliveryCommandMatrix()._store()
                old_record = delivery.record_package(
                    old_pending, {'id': 70, 'name': 'android-package-41-1', 'digest': 'sha256:' + old_digest},
                    job['id'], historical_store, plan=package)
                self.assertEqual(delivery.register_uploaded_package(package, historical_store), old_record)
            manifest.assert_not_called()

            legacy_root = root / 'legacy'
            legacy_store = DeliveryCommandMatrix()._store()
            with (mock.patch.object(delivery, 'ROOT', legacy_root),
                  mock.patch.object(delivery.release, '_store', return_value=legacy_store)):
                legacy_pending = delivery.sign_and_seal(package, {**handoff, 'localBuild': legacy})
            legacy_file = sealed_file = legacy_root / '.artifacts/android-delivery/package.zip'
            legacy_digest = archive.sha256(legacy_file)
            with mock.patch.dict(os.environ, {'AEGIS_ANDROID_PACKAGE_ARTIFACT_ID': '70',
                                              'AEGIS_ANDROID_PACKAGE_ARTIFACT_DIGEST': legacy_digest}):
                legacy_record = delivery.register_uploaded_package(package, legacy_store)
                self.assertEqual(legacy_record['origin'], legacy_pending['origin'])
            manifest.reset_mock()

            pending = delivery.sign_and_seal(package, handoff)
            sealed_file = root / '.artifacts/android-delivery/package.zip'
            package_dir = sealed_file.parent / 'unpacked'
            sealed_manifest = json.loads((package_dir / 'android-manifest.json').read_text())
            self.assertEqual(sealed_manifest['details']['localBuild'], proof)
            with mock.patch.dict(os.environ, {'AEGIS_ANDROID_PACKAGE_ARTIFACT_ID': '70',
                                              'AEGIS_ANDROID_PACKAGE_ARTIFACT_DIGEST': archive.sha256(sealed_file)}):
                reject_drift(lambda: delivery.register_uploaded_package(package, store))
                key = records.allocation(archive.APPLICATION_ID, package['version'], package['build'])
                self.assertIsNone(store.read('package', key))
                self.assertEqual(manifest.call_count, 1)
                with (mock.patch.object(delivery.release, '_assert_current_release_source',
                                        side_effect=lambda _: tool.write_bytes(b'changed during authorization')),
                      self.assertRaisesRegex(ValueError, 'bundletool differs from the compile handoff digest')):
                    delivery.register_uploaded_package(package, store)
                self.assertIsNone(store.read('package', key))
                tool.write_bytes(b'fixture bundletool')
                with (ExitStack() as restore,
                      mock.patch.object(delivery.release, '_assert_current_release_source',
                                        side_effect=lambda _: restore.enter_context(replace_source())),
                      self.assertRaisesRegex(ValueError, 'differs from the configured site and active source')):
                    delivery.register_uploaded_package(package, store)
                self.assertIsNone(store.read('package', key))
                record = delivery.register_uploaded_package(package, store)
                self.assertEqual(record['origin'], pending['origin'])
                self.assertEqual(manifest.call_count, 4)
                with mock.patch.dict(os.environ, {'AEGIS_ANDROID_COMPILED_SITE': proof['siteId'],
                                                  'AEGIS_ANDROID_PRIVATE_BUILD_ROOT': ''}):
                    delivery.retire_producer_output(package)
                    delivery.retire_producer_output(package)
                self.assertFalse(out.exists() or reservation.exists())
                tool.unlink()
                site.rename(root / 'offline-site')
                with mock.patch.dict(os.environ, {'GITHUB_RUN_ATTEMPT': '2', 'AEGIS_ANDROID_DELIVERY_SITE': ''}):
                    self.assertEqual(delivery.register_uploaded_package(package, store), record)
                    sealed_file = legacy_file
                    with mock.patch.dict(os.environ, {'AEGIS_ANDROID_PACKAGE_ARTIFACT_DIGEST': legacy_digest}):
                        self.assertEqual(delivery.register_uploaded_package(package, legacy_store), legacy_record)
                self.assertEqual(manifest.call_count, 4)

    def test_local_compile_rejects_bundletool_drift_before_publication(self):
        with tempfile.TemporaryDirectory() as temp:
            site = Path(temp).resolve()
            out = site / 'src/out/AegisAndroidDelivery-41-1'
            tool = site / delivery.build_snapshots.BUNDLETOOL_JAR
            tool.parent.mkdir(parents=True)
            for parent in tool.parents:
                if parent == site:
                    break
                parent.chmod(0o755)
            tool.write_bytes(b'original bundletool')
            tool.chmod(0o644)
            outputs = site / 'job-output'
            identity = {'sha': SHA, 'tree': TREE, 'version': VERSION, 'build': BUILD}
            env = {'CHROMIUM_ROOT': str(site), 'AEGIS_ANDROID_DELIVERY_SITE': str(site),
                   'GITHUB_RUN_ID': '41', 'GITHUB_RUN_ATTEMPT': '1', 'GITHUB_SHA': SHA,
                   'RUNNER_NAME': 'fixture', 'AEGIS_ANDROID_RELEASE_RUNNER_NAME': 'fixture'}

            run = delivery.subprocess.run

            def compile_fixture(command, *args, **kwargs):
                if command[0] != 'bash':
                    return run(command, *args, **kwargs)
                out.mkdir(mode=0o755)
                (out / 'apks').mkdir(mode=0o755)
                (out / '.aegis-build-owner').write_text(f'41\n{SHA}\n')
                with zipfile.ZipFile(out / 'apks/ChromePublic.aab', 'x') as bundled:
                    bundled.writestr('BundleConfig.pb', b'fixture')
                tool.write_bytes(b'changed during compilation')

            with (mock.patch.dict(os.environ, env, clear=True),
                  mock.patch.object(delivery, 'source_identity', return_value=identity),
                  mock.patch.object(delivery, 'chromium_trees', return_value={'chromium': SHA, 'v8': TREE}),
                  mock.patch.object(delivery.subprocess, 'run', side_effect=compile_fixture),
                  self.assertRaisesRegex(ValueError, 'bundletool changed during compilation')):
                delivery.compile_bundle(simple('Package', 'Alpha'), outputs=outputs)
            self.assertEqual(stat.S_IMODE((site / '.aegis-cipd.lock').stat().st_mode), 0o644)
            self.assertFalse(outputs.exists())
            self.assertIsNone(delivery.published_reservation(site, 41))

    @unittest.skipUnless(os.name == 'posix' and os.geteuid() != 0, 'Private Android builds require an unprivileged POSIX owner')
    def test_workflow_compile_requires_the_registered_builder_on_both_routes(self):
        missing_provider = 'Missing Android private-input provider (API 2)'
        cases = {
            'wrong_uid': 'Android delivery requires the administrator-registered build UID',
            'missing_registration': 'Have the CI administrator restore the protected Android site registration',
            'writable_coordination': 'Registered Android coordination or persistent lock was replaced or is writable by sync',
            'missing_provider': missing_provider,
            'registered_builder': None,
        }
        for route in ('actions', 'operator-vm'):
            for case, error in cases.items():
                with (self.subTest(route=route, case=case),
                      tempfile.TemporaryDirectory() as directory):
                    root = Path(directory).resolve()
                    site, storage, share = root / 'site', root / 'private', root / 'share'
                    source = site / 'src'
                    site.mkdir(mode=0o755)
                    source.mkdir(mode=0o755)
                    storage.mkdir(mode=0o700)
                    share.mkdir()
                    out = source / 'out/AegisAndroidDelivery-41-1'
                    registration = site / delivery.site_locks.SITE_REGISTRATION
                    site_id = 'a' * 32
                    coordination = site / (delivery.site_locks.COORDINATION_PREFIX + site_id)
                    coordination.mkdir(mode=0o755)
                    floor = coordination / 'android-build-counter.json'
                    floor.write_text('{"number":1}')
                    floor.chmod(0o644)
                    lock = site / '.aegis-cipd.lock'
                    lock.touch(mode=0o644)
                    uid = os.geteuid()
                    sync_uid, build_uid = uid + 1, uid + 2 if case == 'wrong_uid' else uid
                    registration.write_text(json.dumps({
                        'schemaVersion': 1, 'siteId': site_id, 'syncUid': sync_uid, 'buildUid': build_uid,
                        'coordinationInode': coordination.stat().st_ino, 'lockInode': lock.stat().st_ino,
                    }))
                    registration.chmod(0o644)
                    if case == 'missing_registration':
                        registration.unlink()
                    elif case == 'writable_coordination':
                        coordination.chmod(0o775)
                    # Simulate account ownership while keeping actual modes and inodes.
                    owners = dict.fromkeys((site, *site.parents, registration, lock), 0)
                    owners.update({source: sync_uid, coordination: build_uid, floor: build_uid})

                    def site_metadata(path, *, follow_symlinks=True):
                        entry = os.stat(path, follow_symlinks=follow_symlinks)
                        if path not in owners:
                            return entry
                        fields = list(entry)
                        fields[4] = owners[path]
                        return os.stat_result(fields)

                    identity = {'sha': SHA, 'tree': TREE, 'version': VERSION, 'build': BUILD}
                    package = simple('Package', 'Alpha', expected_source_sha=SHA, signing_route=route)
                    admission = {'source': {'sha': SHA, 'tree': TREE}, 'runId': 41, 'attempt': 1,
                                 'profile': 'alpha', 'version': VERSION, 'build': BUILD}
                    workflow_output = root / 'workflow-output'
                    workflow_output.write_text('existing=value\n')
                    protected_paths = (floor, workflow_output, source, coordination, share, storage)
                    before = {path: os.stat(path) for path in protected_paths}
                    env = {'CHROMIUM_ROOT': str(site), 'AEGIS_ANDROID_DELIVERY_SITE': str(site),
                           'AEGIS_ANDROID_PRIVATE_BUILD_ROOT': str(storage),
                           'AEGIS_ANDROID_MIN_FREE_GB': '0', 'AEGIS_ANDROID_HANDOFF_ROOT': str(share),
                           'GITHUB_RUN_ID': '41', 'GITHUB_RUN_ATTEMPT': '1', 'GITHUB_SHA': SHA,
                           'RUNNER_NAME': 'fixture', 'AEGIS_ANDROID_RELEASE_RUNNER_NAME': 'fixture',
                           'ANDROID_DELIVERY_PLAN': json.dumps(package), 'GITHUB_OUTPUT': str(workflow_output),
                           'AEGIS_ANDROID_PACKAGE_ADMISSION': json.dumps(admission)}
                    pin = json.loads((delivery.ROOT / 'apps/browser/ci-pins/android.json').read_bytes())
                    driver = {'git': mock.Mock(return_value=SHA),
                              'admit_android_sync': mock.Mock(return_value={'chromiumBase': pin['commit']})}
                    private_out = storage / 'fixture' / out.name

                    def compile_fixture(argv, **kwargs):
                        self.assertEqual(argv, ['bash', str(delivery.ROOT / 'apps/browser/scripts/build-android.sh'),
                                                '--app-bundle', 'alpha'])
                        (private_out / 'apks').mkdir(parents=True)
                        (private_out / '.aegis-build-owner').write_text(f'41\n{SHA}\n')
                        with zipfile.ZipFile(private_out / 'apks/ChromePublic.aab', 'x') as bundle:
                            bundle.writestr('BundleConfig.pb', b'fixture')

                    with (mock.patch.dict(os.environ, env, clear=True),
                          mock.patch.object(Path, 'stat', site_metadata),
                          mock.patch.object(Path, 'lstat', lambda path: site_metadata(path, follow_symlinks=False)),
                          mock.patch.object(sys, 'argv', ['android-delivery.py', 'compile']),
                          mock.patch.object(delivery, 'source_identity', return_value=identity),
                          mock.patch.object(delivery.build_snapshots, 'preflight_private_build', return_value=driver) as provider,
                          mock.patch.object(delivery.build_snapshots, 'scoped_git_trust', return_value=[]),
                          mock.patch.object(delivery.build_snapshots, 'validate_sync_admission'),
                          mock.patch.object(delivery.build_snapshots, 'admitted_package_pins'),
                          mock.patch.object(delivery.signer_inputs, 'require_handoff_mount', return_value=['fixture', '/']),
                          mock.patch.object(delivery.subprocess, 'run', side_effect=compile_fixture) as compiler,
                          mock.patch.object(delivery, 'private_producer_output', return_value=(storage, private_out)),
                          mock.patch.object(delivery, 'chromium_trees', return_value={'chromium': SHA, 'v8': TREE})):
                        if error is None:
                            # Model an existing registered output with its original lifecycle marker.
                            out.parent.mkdir(mode=0o755)
                            out.mkdir(mode=0o755)
                            marker = out / '.aegis-build-owner'
                            marker.write_text(f'41\n{SHA}\n')
                            marker.chmod(0o644)
                            delivery.main()
                            compiler.assert_called_once()
                            self.assertEqual((out / '.aegis-build-owner').read_text(), f'41\n{SHA}\n')
                            self.assertTrue((share / '41-1/unsigned.aab').is_file())
                            self.assertIn(f'producer_site={site_id}\n', workflow_output.read_text())
                            self.assertEqual(delivery.published_reservation(site, 41) is not None, route == 'actions')
                        else:
                            if case == 'missing_provider':
                                provider.side_effect = ValueError(missing_provider)
                            with self.assertRaises(ValueError) as rejection:
                                delivery.main()
                            self.assertEqual(str(rejection.exception), error)
                            if case == 'missing_provider':
                                provider.assert_called_once()
                            else:
                                provider.assert_not_called()
                            compiler.assert_not_called()
                            self.assertFalse(out.parent.exists())
                            self.assertEqual(list(share.iterdir()), [])
                            self.assertEqual(list(storage.iterdir()), [])
                            self.assertEqual(list(coordination.iterdir()), [floor])
                            self.assertEqual(floor.read_text(), '{"number":1}')
                            self.assertEqual(workflow_output.read_text(), 'existing=value\n')
                            for path, previous in before.items():
                                current = os.stat(path)
                                self.assertTrue(os.path.samestat(previous, current), path)
                                self.assertEqual(previous.st_mtime_ns, current.st_mtime_ns, path)

    def test_invalid_private_storage_leaves_no_delivery_output_or_signing_slot(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            site, storage, shared = root / 'site', root / 'private', root / 'shared'
            site.mkdir(mode=0o755)
            (site / 'src').mkdir()
            storage.mkdir(mode=0o700)
            shared.mkdir()
            alias = root / 'alias'
            alias.symlink_to(storage, target_is_directory=True)
            inside = site / 'private'
            inside.mkdir(mode=0o700)
            readonly = root / 'readonly'
            readonly.mkdir(mode=0o700)
            readonly.chmod(0o500)
            exposed = root / 'exposed'
            exposed.mkdir(mode=0o700)
            exposed.chmod(0o750)
            untrusted = root / 'untrusted'
            untrusted.mkdir()
            untrusted.chmod(0o777)
            nested = untrusted / 'private'
            nested.mkdir(mode=0o700)
            out = site / 'src/out/AegisAndroidDelivery-41-1'
            producer = {'source': {'sha': SHA, 'version': VERSION, 'build': BUILD}, 'runId': '41'}
            rows = (
                (None, '0', 'Set AEGIS_ANDROID_PRIVATE_BUILD_ROOT'),
                ('', '0', 'Set AEGIS_ANDROID_PRIVATE_BUILD_ROOT'),
                (root / 'absent', '0', 'existing.*AEGIS_ANDROID_PRIVATE_BUILD_ROOT'),
                (alias, '0', 'physical.*AEGIS_ANDROID_PRIVATE_BUILD_ROOT'),
                (readonly, '0', 'permit creating build jobs' if os.geteuid() != 0 else 'distinct maintenance'),
                (exposed, '0', 'private job directory'),
                (nested, '0', 'Untrusted tool snapshot directory'),
                (inside, '0', 'outside the Chromium installation'),
                (storage, '-1', 'nonnegative GiB count'),
                (storage, 'bad', 'nonnegative GiB count'),
                (storage, '1', 'free-space reserve'),
                (storage, '0', 'distinct maintenance and unprivileged build accounts'),
            )
            for path, reserve, error in rows:
                env = {'AEGIS_ANDROID_HANDOFF_ROOT': str(shared), 'AEGIS_ANDROID_MIN_FREE_GB': reserve}
                if path is not None:
                    env['AEGIS_ANDROID_PRIVATE_BUILD_ROOT'] = str(path)
                with (self.subTest(path=path, reserve=reserve), mock.patch.dict(os.environ, env, clear=True),
                      mock.patch.object(delivery.build_snapshots, 'preflight_private_build'),
                      mock.patch.object(delivery.build_snapshots, 'admit_registered_sync'),
                      mock.patch.object(delivery.signer_inputs, 'require_handoff_mount', return_value=['fixture', '/']),
                      mock.patch.object(delivery.signer_inputs, 'open_new_spool') as allocate,
                      mock.patch.object(delivery.shutil, 'disk_usage', return_value=mock.Mock(free=0)),
                      mock.patch.object(delivery.subprocess, 'run') as compile_command):
                    with self.assertRaisesRegex(ValueError, error):
                        delivery.compile_locked_bundle(simple('Package', 'Alpha'), producer, site, out, None,
                                                       expected_identity=None)
                    allocate.assert_not_called()
                    compile_command.assert_not_called()
                    self.assertFalse(out.parent.exists())
                    self.assertEqual(list(shared.iterdir()), [])

    @unittest.skipUnless(os.name == 'posix' and os.geteuid() != 0, 'Private Android builds require an unprivileged POSIX owner')
    def test_handoff_hashes_the_retained_private_output(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            site, storage, shared = root / 'site', root / 'private', root / 'shared'
            site.mkdir()
            storage.mkdir(mode=0o700)
            shared.mkdir()
            out = site / 'src/out/AegisAndroidDelivery-41-1'
            out.parent.mkdir(parents=True)
            with delivery.site_locks.chromium_site_lock(site, exclusive=True) as lease:
                delivery.producer_site_id(site, lease, create=True)
            job = storage / 'android-build-fixture'
            job.mkdir(mode=0o700)
            private_out = job / 'src/out/AegisAndroidDelivery-41-1'
            identity = {'sha': SHA, 'version': VERSION, 'build': BUILD}
            lstat = Path.lstat
            check_storage = delivery.require_private_build_storage

            def donor_lstat(path):
                metadata = lstat(path)
                if path == site / 'src':
                    fields = list(metadata)
                    fields[4] = os.geteuid() + 1
                    return os.stat_result(fields)
                return metadata

            def split_account_storage(site):
                with mock.patch.object(Path, 'lstat', donor_lstat):
                    check_storage(site)

            def compile_fixture(*args, **kwargs):
                (private_out / 'apks').mkdir(parents=True)
                (private_out / '.aegis-build-owner').write_text(f'41\n{SHA}\n')
                with zipfile.ZipFile(private_out / 'apks/ChromePublic.aab', 'w') as bundle:
                    bundle.writestr('BundleConfig.pb', b'private verified output')
                delivery.build_snapshots.record_snapshot(site, out, job, {'sourceVerified': True})
                # The maintenance tree changes after the compiler returns.
                (out / 'apks').mkdir(parents=True)
                (out / 'apks/ChromePublic.aab').write_bytes(b'injected public output')
            with (mock.patch.dict(os.environ, {'AEGIS_ANDROID_PRIVATE_BUILD_ROOT': str(storage),
                                              'AEGIS_ANDROID_MIN_FREE_GB': '1',
                                              'AEGIS_ANDROID_HANDOFF_ROOT': str(shared)}),
                  mock.patch.object(delivery.build_snapshots, 'preflight_private_build'),
                  mock.patch.object(delivery.build_snapshots, 'admit_registered_sync'),
                  mock.patch.object(delivery, 'require_private_build_storage', side_effect=split_account_storage),
                  mock.patch.object(shutil, 'disk_usage', return_value=mock.Mock(free=1024**3)) as capacity,
                  mock.patch.object(delivery.subprocess, 'run', side_effect=compile_fixture),
                  mock.patch.object(delivery, 'source_identity', return_value=identity),
                  mock.patch.object(delivery, 'chromium_trees', side_effect=lambda path:
                                    {'chromium': SHA, 'v8': TREE} if path == job else self.fail('live source used')),
                  mock.patch.object(delivery.signer_inputs, 'require_handoff_mount', return_value=['fixture', '/'])):
                handoff = delivery.compile_locked_bundle(
                    {**simple('Package', 'Alpha'), 'signing_route': 'operator-vm'},
                    {'source': identity, 'runId': '41'}, site, out, None, expected_identity=None)
            capacity.assert_called_once_with(storage)
            expected = archive.sha256(private_out / 'apks/ChromePublic.aab')
            self.assertEqual(handoff['sha256'], {'unsigned.aab': expected})
            self.assertEqual(archive.sha256(shared / '41-1/unsigned.aab'), expected)
            self.assertNotEqual(archive.sha256(out / 'apks/ChromePublic.aab'), expected)


class ReservationReleaseMatrix(unittest.TestCase):
    def test_reservation_release_syncs_coordination_before_removing_bindings(self):
        for shared, legacy, fault in ((False, False, None), (False, False, 'rename-visible'),
                                       (True, True, None), (True, False, 'witness'),
                                       (True, False, 'rename-visible'), (True, False, 'rename-rolled-back')):
            with self.subTest(shared=shared, legacy=legacy, fault=fault), tempfile.TemporaryDirectory() as temp:
                site = Path(temp).resolve()
                output = site / 'src/out/AegisAndroidDelivery-41-1'
                spool = site / 'handoff/41-1' if shared else None
                identity = 'b' * 64 if shared else 'local'
                with (delivery.site_locks.chromium_site_lock(site, exclusive=True, inspect_git=False) as lease,
                      mock.patch.object(delivery, 'producer_spool', return_value=(spool, identity))):
                    if not legacy:
                        delivery.producer_site_id(site, lease, create=True)
                    coordination = site if legacy else delivery.site_locks.site_coordination(site)
                    name = f'{delivery.site_locks.RESERVATION_PREFIX}41-{SHA}-{identity}-' + 'd' * 32
                    reservation = coordination / name
                    reservation.mkdir()
                    bindings = delivery.volume_bindings(reservation, output, spool)
                    for marker in bindings:
                        marker.mkdir(parents=True)
                    calls = []
                    real_sync = os.fsync

                    def sync(fd):
                        info = os.fstat(fd)
                        if os.path.samestat(info, coordination.stat()):
                            current = delivery.published_reservation(site, 41)
                            if current == reservation:
                                self.assertTrue(legacy)
                                step = 'legacy site identity'
                            else:
                                step = 'rename' if current else 'final unlink'
                            self.assertEqual([marker.exists() for marker in bindings], [bool(current)] * len(bindings))
                        else:
                            marker, = (marker for marker in bindings if os.path.samestat(info, marker.parent.stat()))
                            step = 'witness' if reservation.exists() else 'binding'
                            self.assertEqual(marker.exists(), step == 'witness')
                        calls.append(step)
                        if fault and step == fault.split('-')[0]:
                            raise OSError(f'fixture {step} fsync failure')
                        real_sync(fd)

                    def release_fixture():
                        with (delivery.retirement_mounts(site, output, 41, lease) as mounts,
                              delivery.release_reservation(site, output, 41, SHA, 'recover', lease, mounts)):
                            pass

                    with mock.patch.object(os, 'fsync', side_effect=sync):
                        if fault:
                            with self.assertRaisesRegex(OSError, 'fixture .* fsync failure'):
                                release_fixture()
                            self.assertEqual(calls, ['witness'] if fault == 'witness' else ['witness'] * len(bindings) + ['rename'])
                            self.assertTrue(all(marker.is_dir() for marker in bindings))
                            if fault == 'rename-rolled-back':
                                # Model the active name reappearing after rollback of the unsynced rename.
                                delivery.published_reservation(site, 41).rename(reservation)
                            active = reservation.exists()
                            witnesses = [list(marker.parent.glob('.aegis-delivery-volume-*')) for marker in bindings]
                            calls.clear()
                            fault = None
                        else:
                            active, witnesses = True, None
                        release_fixture()
                    if witnesses is not None:
                        self.assertEqual(witnesses, [list(marker.parent.glob('.aegis-delivery-volume-*')) for marker in bindings])
                self.assertEqual(calls, (['legacy site identity'] if legacy else [])
                                 + ['witness'] * (len(bindings) if active else 0) + ['rename']
                                 + ['binding'] * len(bindings) + ['final unlink'])
                self.assertIsNone(delivery.current_reservation(site, output, 41, SHA, spool, identity))
                self.assertFalse(any(marker.exists() for marker in bindings))


class DeliveryCommandMatrix(unittest.TestCase):
    def setUp(self):
        # These cases isolate delivery lifecycle contracts with fake compilers.
        # Snapshot ownership and hostile source mutation have separate fixtures.
        resolver = mock.patch.object(delivery, 'private_producer_output',
                                     side_effect=lambda site, output: (site, output))
        self.resolve_private_output = resolver.start()
        self.addCleanup(resolver.stop)
        storage = mock.patch.object(delivery, 'require_private_build_storage')
        storage.start()
        self.addCleanup(storage.stop)
        policy = mock.patch.object(delivery.site_locks, 'android_build_uses_private_inputs', return_value=True)
        policy.start()
        self.addCleanup(policy.stop)
        for boundary in ('preflight_private_build', 'admit_registered_sync'):
            admission = mock.patch.object(delivery.build_snapshots, boundary)
            admission.start()
            self.addCleanup(admission.stop)

    def public_owner_fixture(self, out):
        out.mkdir(mode=0o755, parents=True)
        marker = out / '.aegis-build-owner'
        marker.touch(mode=0o644)
        marker.write_text(f'41\n{SHA}\n')
        return marker

    def private_bundle_fixture(self, site, out, *, with_bundle=True):
        job = site / 'fixture-private-job'
        private_out = job / 'src/out' / out.name
        (private_out / 'apks').mkdir(parents=True)
        (private_out / '.aegis-build-owner').write_text(f'41\n{SHA}\n')
        aab = private_out / 'apks/ChromePublic.aab'
        if with_bundle:
            with zipfile.ZipFile(aab, 'x') as bundle:
                bundle.writestr('BundleConfig.pb', b'fixture')
        self.resolve_private_output.side_effect = None
        self.resolve_private_output.return_value = (job, private_out)
        return aab

    @contextmanager
    def retained_bundletool_fixture(self, site, storage):
        storage.mkdir(mode=0o700)
        site_lock = delivery.site_locks.chromium_site_lock
        active = False
        retained_record = None

        @contextmanager
        def lock(registered, **options):
            nonlocal active
            with site_lock(registered, **options) as fd:
                active = not options['exclusive']
                try:
                    yield fd
                finally:
                    active = False

        def resolve(registered, output, parent):
            nonlocal retained_record
            self.assertTrue(active)
            self.assertEqual((registered, parent), (site, storage))
            retained_record = {'job': str(site), 'privateOutput': str(output), 'verified': {'fixtureSeal': True}}
            return retained_record

        def stage(record, destination, *, site, output, descriptor):
            self.assertTrue(active)
            self.assertIs(record, retained_record)
            self.assertEqual((site, output), (Path(record['job']), Path(record['privateOutput'])))
            self.assertIsNotNone(descriptor)
            delivery.site_locks.check_site_lock(site, descriptor)
            self.assertFalse(destination.is_relative_to(site))
            destination.write_bytes(b'verified fixture bundletool')
            destination.chmod(0o600)
            return destination

        with (mock.patch.dict('os.environ', {'AEGIS_ANDROID_PRIVATE_BUILD_ROOT': str(storage)}),
              mock.patch.object(delivery.site_locks, 'chromium_site_lock', side_effect=lock) as lease,
              mock.patch.object(delivery.build_snapshots, 'private_packaging_required', return_value=True),
              mock.patch.object(delivery.build_snapshots, 'retained_snapshot', side_effect=resolve) as retained,
              mock.patch.object(delivery.build_snapshots, 'stage_retained_bundletool',
                                side_effect=stage, create=True) as bundletool):
            yield lease, retained, bundletool, lambda: active

    def test_existing_output_cannot_be_claimed_or_allocate_a_signing_slot(self):
        for contents in ('foreign file', 'empty', 'extra with marker', 'wrong marker', 'symlink marker',
                         'hardlinked marker', 'writable marker', 'writable directory', 'symlink directory'):
            with self.subTest(contents=contents), tempfile.TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                site, shared = root / 'site', root / 'shared'
                shared.mkdir()
                out = site / 'src/out/AegisAndroidDelivery-41-1'
                actual = root / 'other' if contents == 'symlink directory' else out
                actual.mkdir(mode=0o755, parents=True)
                marker = actual / '.aegis-build-owner'
                expected = f'41\n{SHA}\n'
                if contents in ('foreign file', 'extra with marker'):
                    (actual / 'evidence').write_bytes(b'untouched evidence')
                if contents in ('symlink marker', 'hardlinked marker'):
                    target = root / 'other-marker'
                    target.touch(mode=0o644)
                    target.write_text(expected)
                    if contents == 'symlink marker':
                        marker.symlink_to(target)
                    else:
                        os.link(target, marker)
                elif contents not in ('foreign file', 'empty'):
                    marker.touch(mode=0o644)
                    marker.write_text('wrong\n' if contents == 'wrong marker' else expected)
                if contents == 'writable directory':
                    actual.chmod(0o770)
                if contents == 'writable marker':
                    marker.chmod(0o660)
                if contents == 'symlink directory':
                    out.parent.mkdir(parents=True)
                    out.symlink_to(actual, target_is_directory=True)
                before = {path.name: (path.lstat(), path.read_bytes()) for path in actual.iterdir()}
                producer = {'source': {'sha': SHA, 'version': VERSION, 'build': BUILD}, 'runId': '41'}
                with (mock.patch.dict(os.environ, {'AEGIS_ANDROID_HANDOFF_ROOT': str(shared)}),
                      mock.patch.object(delivery.signer_inputs, 'require_handoff_mount', return_value=['fixture', '/']),
                      mock.patch.object(delivery.signer_inputs, 'open_new_spool') as allocate,
                      mock.patch.object(delivery.subprocess, 'run') as compile_command):
                    with self.assertRaisesRegex(ValueError, 'ownership|lifecycle marker'):
                        delivery.compile_locked_bundle(simple('Package', 'Alpha'), producer, site, out, None, expected_identity=None)
                    allocate.assert_not_called()
                    compile_command.assert_not_called()
                after = {path.name: (path.lstat(), path.read_bytes()) for path in actual.iterdir()}
                self.assertEqual({name: (row.st_ino, row.st_mode, data) for name, (row, data) in before.items()},
                                 {name: (row.st_ino, row.st_mode, data) for name, (row, data) in after.items()})

    def test_failed_split_build_retains_its_marker_and_slot_without_reserving(self):
        with tempfile.TemporaryDirectory() as directory:
            site = Path(directory).resolve()
            out = site / 'src/out/AegisAndroidDelivery-41-1'
            out.parent.mkdir(parents=True)
            share = site / 'share'
            share.mkdir()
            producer = {'source': {'sha': SHA, 'version': VERSION, 'build': BUILD}, 'runId': '41'}
            with (mock.patch.dict(os.environ, {'AEGIS_ANDROID_HANDOFF_ROOT': str(share)}),
                  mock.patch.object(delivery.signer_inputs, 'require_handoff_mount', return_value=['fixture', '/']),
                  mock.patch.object(delivery.subprocess, 'run', side_effect=subprocess.CalledProcessError(1, 'build')) as build):
                with self.assertRaises(subprocess.CalledProcessError):
                    delivery.compile_locked_bundle(simple('Package', 'Alpha'), producer, site, out, None, expected_identity=None)
                marker = out / '.aegis-build-owner'
                original = marker.stat()
                self.assertEqual(marker.read_text(), f'41\n{SHA}\n')
                self.assertEqual(list(out.iterdir()), [marker])
                self.assertEqual(list((share / '41-1').iterdir()), [])
                self.assertIsNone(delivery.published_reservation(site, 41))
                with self.assertRaises(FileExistsError):
                    delivery.compile_locked_bundle(simple('Package', 'Alpha'), producer, site, out, None, expected_identity=None)
                build.assert_called_once()
                self.assertTrue(os.path.samestat(original, marker.stat()))
                self.assertEqual(original.st_mtime_ns, marker.stat().st_mtime_ns)

    def test_query_record_and_play_stage_matrix(self):
        admitted = simple('发布核对 / Release Wait', 'Release')
        delivery.validate_query(admitted)
        admitted['track'] = 'production'
        with self.assertRaises(ValueError):
            delivery.validate_query(admitted)
        with (tempfile.TemporaryDirectory() as temp,
              mock.patch.dict('os.environ', {'GITHUB_SHA': SHA, 'GITHUB_RUN_ID': '43', 'GITHUB_RUN_ATTEMPT': '1',
                                            'GITHUB_STEP_SUMMARY': str(Path(temp) / 'summary.md')}),
              mock.patch.object(delivery.release, '_assert_current_release_source') as verify_main,
              mock.patch.object(delivery.release, 'load_upload_run', return_value=evidence()['upload_run']) as get_run):
            root = Path(temp)
            summary = root / 'summary.md'
            directory, digest, origin = sealed_package(root)
            pending = {'origin': origin, 'profile': 'release', 'version': VERSION, 'build': BUILD, 'manifestSha256': digest}
            artifact = {'id': 70, 'digest': 'sha256:' + '11' * 32, 'name': 'android-package-41-1'}
            store = self._store()
            verify_main.side_effect = ValueError('Producer source is no longer current')
            with self.assertRaisesRegex(ValueError, 'no longer current'):
                delivery.record_package(pending, artifact, 11, store)
            self.assertIsNone(store.read('package', records.allocation(archive.APPLICATION_ID, VERSION, BUILD)))
            verify_main.side_effect = None
            delivery.record_package(pending, artifact, 11, store)
            self.assertEqual(delivery.record_package(pending, artifact, 11, store)['artifact_id'], 70)
            with self.assertRaises(ValueError):
                delivery.record_package(pending, {**artifact, 'id': 71}, 11, store)
            calls = []

            class Client:
                def check_test_track(self, code, track, *, authorize_write):
                    authorize_write()

                def upload_draft(self, aab, code, track, *, authorize_write):
                    authorize_write()
                    calls.append(('upload', track, code))
                    return {'status': 'uploaded_draft', 'packageName': archive.APPLICATION_ID,
                            'track': track, 'releaseStatus': 'draft', 'versionCode': code,
                            'trackVersionCodes': {'internal': [], 'beta': ['99']}}

                def update_track(self, code, track, state, fraction, *, authorize_write, pending_codes=None,
                                 expected_existing=None, upload_track=None):
                    authorize_write()
                    if track == 'beta':
                        assert pending_codes == ['99', BUILD] and expected_existing == ['99'] and upload_track == 'internal'
                    calls.append(('track', track, state, fraction))
                    return {'status': state, 'track': track}

            staged = {'operation': 'upload', 'profile': 'release', 'version': VERSION, 'build': BUILD, 'track': 'internal',
                      'package_run_id': '41', 'source_attempt': '1', 'manifest_sha256': digest}
            for invalid in ({'manifest_sha256': 'e' * 64}, {'source_attempt': '2'}, {'package_run_id': '42'}):
                with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                    delivery.play_stage({**staged, **invalid}, directory, Client(), store)
                self.assertIsNone(store.read('upload-start', records.allocation(archive.APPLICATION_ID, VERSION, BUILD)))
            marker = directory / 'package-origin.json'
            original = marker.read_bytes()
            marker.write_text(json.dumps({**origin, 'sourceTree': 'e' * 40}))
            with self.assertRaisesRegex(ValueError, 'approved producer'):
                delivery.play_stage(staged, directory, Client(), store)
            marker.write_bytes(original)
            self.assertEqual(calls, [])
            submitted = {**staged, 'operation': 'submit', 'track': 'production', 'upload_run_id': '43'}
            with self.assertRaisesRegex(ValueError, 'recorded Play upload'):
                delivery.play_stage(submitted, directory, Client(), store)
            verify_main.side_effect = ValueError('source is no longer current')
            with self.assertRaisesRegex(ValueError, 'no longer current'):
                delivery.play_stage(staged, directory, Client(), store)
            self.assertEqual(calls, [])
            verify_main.side_effect = None
            delivery.play_stage(staged, directory, Client(), store)
            self.assertEqual(calls, [('upload', 'internal', 2007000339)])
            target = summary.read_text().split('`')[1]
            self.assertEqual(receipt.decode(target)['upload_run_id'], '43')
            with self.assertRaises(ValueError):
                delivery.play_stage(staged, directory, Client(), store)
            for bad_run in ('', '44'):
                with self.assertRaisesRegex(ValueError, 'recorded Play upload'):
                    delivery.play_stage({**submitted, 'upload_run_id': bad_run}, directory, Client(), store)
            run = evidence()['upload_run']
            run['jobs'][0]['conclusion'] = 'skipped'
            get_run.return_value = run
            with self.assertRaisesRegex(ValueError, 'store'):
                delivery.play_stage(submitted, directory, Client(), store)
            self.assertEqual(len(calls), 1)
            get_run.return_value = evidence()['upload_run']
            delivery.play_stage({**submitted, 'operation': 'distribute', 'track': 'beta', 'user_fraction': '0.1'},
                                directory, Client(), store)
            delivery.play_stage(submitted, directory, Client(), store)
            self.assertEqual(calls[-2], ('track', 'beta', 'inProgress', '0.1'))
            self.assertEqual(calls[-1], ('track', 'production', 'completed', ''))
            delivery.play_stage({**submitted, 'operation': 'distribute', 'track': 'beta', 'user_fraction': ''},
                                directory, Client(), store)
            self.assertEqual(calls[-1], ('track', 'beta', 'completed', ''))

    def test_import_checks_exact_producer_before_downloading(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            sealed, manifest_digest, origin = sealed_package(root)
            bundle = root / 'fixture.zip'
            archive.zip_flat(sealed, bundle)
            value = evidence()
            record = {**value['package_record'], 'origin': origin}
            run = value['package_run']
            store = mock.Mock()
            store.read.return_value = record
            approved = {'operation': 'upload', 'profile': 'release', 'version': VERSION, 'build': BUILD,
                        'package_run_id': '41', 'source_attempt': '1', 'manifest_sha256': manifest_digest}

            def download(run_id, artifact_id, destination, *, expected_digest):
                self.assertEqual((run_id, artifact_id, expected_digest), (41, 70, record['artifact_digest']))
                destination.write_bytes(bundle.read_bytes())

            with (mock.patch.dict('os.environ', {'GITHUB_RUN_ID': '42', 'GITHUB_SHA': SHA}),
                  mock.patch.object(delivery.release, '_get_run', return_value=run),
                  mock.patch.object(delivery.release, '_get_jobs', return_value=run['jobs']),
                  mock.patch.object(delivery.release, '_api', return_value={'sha': SHA, 'tree': {'sha': 'f' * 40}}) as api,
                  mock.patch.object(delivery.release, 'download_package_artifact', side_effect=download) as fetch):
                with mock.patch.dict('os.environ', {'GITHUB_SHA': 'c' * 40}):
                    with self.assertRaisesRegex(ValueError, 'admitted workflow source'):
                        delivery.import_package(approved, store, root / 'stale')
                fetch.assert_not_called()
                with self.assertRaisesRegex(ValueError, 'producer tree'):
                    delivery.import_package(approved, store, root / 'rejected')
                fetch.assert_not_called()
                api.return_value = {'sha': SHA, 'tree': {'sha': TREE}}
                run['status'] = 'in_progress'
                with self.assertRaisesRegex(ValueError, 'producer run identity'):
                    delivery.import_package(approved, store, root / 'unfinished')
                run.update(status='completed', conclusion='failure')
                run['jobs'][0]['conclusion'] = 'failure'
                with self.assertRaisesRegex(ValueError, 'Required job did not succeed'):
                    delivery.import_package(approved, store, root / 'failed-producer')
                fetch.assert_not_called()
                run['jobs'][0]['conclusion'] = 'success'
                manifest = delivery.import_package(approved, store, root / 'admitted')
                self.assertEqual(manifest['source'], {'sha': SHA, 'tree': TREE, 'dirty': False})
                self.assertEqual(fetch.call_count, 1)

    def test_oversized_archive_stops_before_sealed_package_artifact(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            sealed, _, _ = sealed_package(root)
            member_bytes = sum(path.stat().st_size for path in sealed.iterdir())
            identity = {'sha': SHA, 'tree': TREE, 'version': VERSION, 'build': BUILD}
            package_plan = {'profile': 'release', 'version': VERSION, 'build': BUILD}
            for limit, error in ((member_bytes - 1, 'members exceed'), (member_bytes, 'archive size limit')):
                with self.subTest(limit=limit):
                    release_root = root / str(limit)
                    (release_root / '.artifacts/android-delivery').mkdir(parents=True)
                    with (mock.patch.object(delivery, 'ROOT', release_root),
                          mock.patch.object(delivery.archive, 'MAX_MEMBER', limit)):
                        with self.assertRaisesRegex(ValueError, error):
                            delivery.seal_package(package_plan, identity, root / 'app.aab',
                                                  root / 'symbols.zip', 'cd' * 32, 41)
                    self.assertFalse((release_root / '.artifacts/android-delivery/package.zip').exists())

    def test_source_identity_reads_committed_android_coordinate(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            metadata = root / 'apps/browser/args/android-delivery-version.json'
            metadata.parent.mkdir(parents=True)
            metadata.write_text(json.dumps({'productVersion': '12.0.0.453'}))
            with mock.patch.object(delivery, 'git_output', side_effect=['', SHA, TREE]):
                self.assertEqual(delivery.source_identity(root),
                                 {'sha': SHA, 'tree': TREE, 'version': '12.0.0.453', 'build': '2008000453'})
            metadata.write_text(json.dumps({'productVersion': '12.0.1.10000'}))
            with mock.patch.object(delivery, 'git_output', side_effect=['', SHA, TREE]):
                with self.assertRaisesRegex(ValueError, 'allocation'):
                    delivery.source_identity(root)

    def test_retirement_rejects_invalid_or_mixed_legacy_metadata(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            metadata = root / 'apps/browser/args/android-delivery-version.json'
            metadata.parent.mkdir(parents=True)
            legacy = {'versionName': '0.8.0', 'versionCode': '1'}
            for invalid in ({**legacy, 'versionName': '0.8.0.1'}, {**legacy, 'versionCode': 1},
                            {**legacy, 'versionCode': '0'}, {**legacy, 'versionCode': '2100000001'},
                            {**legacy, 'productVersion': '12.0.0.455'}, {'versionName': '0.8.0'}):
                metadata.write_text(json.dumps(invalid))
                with (self.subTest(invalid=invalid),
                      mock.patch.object(delivery, 'git_output', side_effect=['', SHA, TREE]),
                      self.assertRaises(ValueError)):
                    delivery.source_identity(root, retiring_original=True)

    def test_original_producer_retirement_before_access_core_driver(self):
        self.check_original_producer_retirement({'versionName': '0.8.0', 'versionCode': '1'}, '0.8.0', '1')

    def test_original_producer_retirement_with_product_version(self):
        self.check_original_producer_retirement({'productVersion': '12.0.0.455'}, '12.0.0.455', '2008000455')

    def check_original_producer_retirement(self, values, version, build):
        with tempfile.TemporaryDirectory() as temp:
            site = Path(temp).resolve()
            root = site / 'product'
            scripts = root / 'apps/browser/scripts'
            scripts.mkdir(parents=True)
            metadata = scripts.parent / 'args/android-delivery-version.json'
            metadata.parent.mkdir()
            metadata.write_text(json.dumps(values))
            for name in ('build-android.sh', 'android-build-profile.sh', 'common.sh'):
                (scripts / name).write_text('# original\n')

            def git(*args):
                return subprocess.check_output(['git', '-C', str(root), *args], text=True).strip()

            git('init', '-q')
            git('add', 'apps')
            git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
                'commit', '--no-gpg-sign', '-qm', 'Pre-core producer')
            sha = git('rev-parse', 'HEAD')
            if 'productVersion' in values:
                with self.assertRaises(subprocess.CalledProcessError):
                    delivery.source_identity(root)
            else:
                with self.assertRaisesRegex(ValueError, 'productVersion'):
                    delivery.source_identity(root)
            plan = simple('Package', 'Alpha', version, build)
            record = {**plan, 'origin': {'runId': 41, 'attempt': 1, 'sourceSha': sha,
                                         'sourceTree': git('rev-parse', 'HEAD^{tree}')}}
            output = site / 'src/out/AegisAndroidDelivery-41-1'
            output.mkdir(parents=True)
            (output / '.aegis-producer').write_text(f'41\n{sha}\n')
            env = {'GITHUB_RUN_ID': '41', 'GITHUB_SHA': sha, 'CHROMIUM_ROOT': str(site),
                   'AEGIS_ANDROID_RETIRE_SOURCE': str(root)}
            with (mock.patch.dict(os.environ, env, clear=True),
                  mock.patch.object(delivery.release, '_store', return_value=mock.Mock(read=lambda *args: record)),
                  mock.patch.object(delivery, 'require_legacy_signing_route')):
                git('update-index', '--skip-worktree', 'apps/browser/scripts/common.sh')
                (scripts / 'common.sh').write_text('# substituted\n')
                with self.assertRaisesRegex(ValueError, 'producer commit: apps/browser/scripts/common.sh'):
                    delivery.retire_producer_output(plan)
                self.assertTrue(output.exists())
                (scripts / 'common.sh').write_text('# original\n')
                for mismatch in ({'version': '0.9.0'}, {'build': '2'}):
                    with mock.patch.dict(record, mismatch), self.assertRaisesRegex(ValueError, 'producer version'):
                        delivery.retire_producer_output({**plan, **mismatch})
                    self.assertTrue(output.exists())
                with mock.patch.dict(record['origin'], sourceTree='f' * 40), self.assertRaisesRegex(ValueError, 'sealed'):
                    delivery.retire_producer_output(plan)
                self.assertTrue(output.exists())
                delivery.retire_producer_output(plan)
                self.assertFalse(output.exists())

    def test_bundle_shell_drivers_must_match_the_committed_checkout(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            scripts = root / 'apps/browser/scripts'
            scripts.mkdir(parents=True)
            drivers = [scripts / name for name in ('build-android.sh', 'build-android-access-core.sh', 'android-build-profile.sh', 'common.sh')]
            for driver in drivers:
                driver.write_text('# committed shell driver\n')
            def git(*args):
                return subprocess.check_output(['git', '-C', str(root), *args], text=True).strip()
            git('init', '-q')
            git('add', 'apps/browser/scripts')
            git('-c', 'user.name=CI test', '-c', 'user.email=ci@example.invalid',
                'commit', '--no-gpg-sign', '-qm', 'Commit bundle drivers')
            sha = git('rev-parse', 'HEAD')
            delivery.verify_bundle_shell_drivers(root, sha)
            for driver in drivers:
                with self.subTest(driver=driver.name):
                    git('update-index', '--skip-worktree', str(driver.relative_to(root)))
                    driver.write_text('# uncommitted shell driver\n')
                    self.assertEqual(git('status', '--porcelain'), '')
                    with self.assertRaisesRegex(ValueError, f'producer commit: apps/browser/scripts/{driver.name}'):
                        delivery.verify_bundle_shell_drivers(root, sha)
                    with self.assertRaisesRegex(ValueError, f'producer commit: apps/browser/scripts/{driver.name}'):
                        delivery.verify_bundle_shell_drivers(root, sha, retiring_original=True)
                    driver.write_text('# committed shell driver\n')

    def test_emulated_arm64_bundle_uses_x64_host_tools(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            checkout = root / 'product'
            browser = checkout / 'apps/browser'
            (browser / 'scripts/ci').mkdir(parents=True)
            (browser / 'args').mkdir()
            repo_browser = delivery.ROOT / 'apps/browser'
            for path in ('scripts/build-android.sh', 'scripts/android-build-profile.sh', 'scripts/common.sh',
                         'scripts/verify-build-source.py', 'scripts/ci/android_apk.py',
                         'scripts/ci/android_build_snapshot.py', 'scripts/ci/android_cipd.py',
                         'scripts/ci/candidate.py', 'scripts/release-contract.py',
                         'scripts/macos_sparkle.py', 'scripts/android_version.py',
                         'args/aegis-android.gn', 'args/android-delivery-version.json', 'CHROMIUM_VERSION'):
                shutil.copyfile(repo_browser / path, browser / path)
            def git(*args):
                return subprocess.check_output(['git', '-C', str(checkout), *args], text=True).strip()
            (browser / 'scripts/build-android-access-core.sh').write_text('touch "$2/core-built"\n')
            (browser / 'scripts/build-android-torrent.sh').write_text('exit 0\n')
            git('init', '--quiet')
            git('add', 'apps/browser')
            git('-c', 'user.name=CI test', '-c', 'user.email=ci@example.invalid',
                'commit', '--no-gpg-sign', '-qm', 'Commit Android template')
            source_sha = git('rev-parse', 'HEAD')
            template = 'apps/browser/args/aegis-android.gn'
            git('update-index', '--skip-worktree', template)
            with (checkout / template).open('a') as args_file:
                args_file.write('\nandroid_static_analysis = false # hidden-local-edit\n')
            profile = 'apps/browser/scripts/android-build-profile.sh'
            git('update-index', '--skip-worktree', profile)
            (checkout / profile).write_text('echo fixture-working-profile >&2\nexit 99\n')
            chromium = root / 'chromium'
            chromium.mkdir(mode=0o755)
            (chromium / 'src').mkdir(mode=0o755)
            (chromium / '.aegis-cipd.lock').touch(mode=0o644)
            (chromium / '.gclient').write_text("target_os = ['android']\n")
            depot = root / 'depot'
            depot.mkdir()
            commands = {
                'uname': '#!/bin/bash\nif [[ "$1" == "-s" ]]; then echo Linux; else echo "$TEST_HOST_ARCH"; fi\n',
                'python3': '#!/bin/bash\n'
                           'if [[ "$1" == -B && "$2" == */verify-file-viewer-resources.py ]]; then exit 0; fi\n'
                           'if [[ "$1" == */verify-build-source.py ]]; then\n'
                           '  if [[ -f "$TEST_GN_ARGS" ]]; then\n'
                           '    [[ "${TEST_SOURCE_DRIFT:-}" != 1 ]] || exit 1\n'
                           '  fi\n'
                           '  exit 0\n'
                           'fi\n'
                           'exec "$TEST_PYTHON" "$@"\n',
                'gn': '#!/bin/bash\n'
                      'case "$1" in\n'
                      '  format) test "$2" = --stdin && cat ;;\n'
                      '  gen)\n'
                      '    printf "%s\n" "${3#--args=}" > "$TEST_GN_ARGS" && cp "$TEST_GN_ARGS" "$2/args.gn"\n'
                      '    shift 3 && printf "%s\n" "$@" >> "$TEST_GN_ARGS" ;;\n'
                      '  args)\n'
                      '    cpu=arm64\n'
                      '    if [[ "$TEST_HOST_ARCH" == x86_64 ]] || grep -Fxq \'host_cpu = "x64"\' "$TEST_GN_ARGS"; then\n'
                      '      cpu=x64\n'
                      '    fi\n'
                      '    effective="$TEST_GN_EFFECTIVE_ARGS"\n'
                      '    if [[ "${TEST_EFFECTIVE_DRIFT:-}" == 1 && -f "$2/ninja-completed" ]]; then\n'
                      '      effective="$(sed \'s/"false"/"true"/\' <<< "$effective")"\n'
                      '    fi\n'
                      '    printf "%s\n" "$effective" | sed "s/FIXTURE_HOST_CPU/$cpu/g" ;;\n'
                      '  *) exit 2 ;;\n'
                      'esac\n',
                'autoninja': '#!/bin/bash\n'
                             'test "$1" = -C && test "$3" = chrome_public_bundle || exit 95\n'
                             'if [[ "${TEST_ARGS_DRIFT:-}" == 1 ]]; then\n'
                             '  printf \'android_override_version_code = "999"\\n\' >> "$2/args.gn"\n'
                             'fi\n'
                             'mkdir -p "$2/apks" && echo fixture-aab > "$2/apks/ChromePublic.aab"\n'
                             'touch "$2/ninja-completed"\n',
            }
            for name, contents in commands.items():
                path = chromium / 'src/buildtools/linux64/gn' if name == 'gn' else depot / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(contents)
                path.chmod(0o755)
            policy = receipt.android_version
            current = policy.coordinates(policy.read_product(delivery.ROOT / 'apps/browser'))
            for run_id, arch, experimental, allowed, expected, profile, channel, product in (
                    ('41', 'aarch64', 'true', '', True, 'alpha', 'canary', 'alpha'),
                    ('42', 'arm64', 'true', '', True, 'beta', 'beta', 'beta'),
                    ('43', 'x86_64', 'true', '', False, 'release', 'stable', 'stable'),
                    ('44', 'aarch64', '', '1', True, 'alpha', 'canary', 'alpha')):
                with self.subTest(arch=arch, experimental=experimental, profile=profile):
                    effective_args = json.dumps([
                        {'name': 'aegis_android_internal_access_options', 'default': {'value': 'false'}},
                        {'name': 'aegis_android_access_product_channel', 'default': {'value': f'"{product}"'}},
                        {'name': 'android_channel', 'default': {'value': f'"{channel}"'}},
                        {'name': 'chrome_public_manifest_package', 'default': {'value': '"com.gcsa.aegis"'}},
                        {'name': 'host_cpu', 'default': {'value': '"FIXTURE_HOST_CPU"'}},
                        {'name': 'target_os', 'default': {'value': '"android"'}},
                        {'name': 'target_cpu', 'default': {'value': '"arm64"'}},
                    ])
                    version, code = ('0.8.0', 1) if run_id == '44' else current
                    captured = root / f'gn-{run_id}.txt'
                    env = {**os.environ, 'CHROMIUM_ROOT': str(chromium), 'DEPOT_TOOLS_DIR': str(depot),
                           'PATH': str(depot) + os.pathsep + os.environ['PATH'], 'TEST_HOST_ARCH': arch,
                           'TEST_GN_ARGS': str(captured), 'TEST_GN_EFFECTIVE_ARGS': effective_args,
                           'AEGIS_ANDROID_EXPERIMENTAL_ARM64': experimental,
                           'AEGIS_ANDROID_ALLOW_ARM64_HOST': allowed, 'AEGIS_ANDROID_MIN_FREE_GB': '0',
                           'TEST_PYTHON': sys.executable,
                           'AEGIS_ANDROID_VERSION_NAME': version, 'AEGIS_ANDROID_VERSION_CODE': str(code),
                           'GITHUB_RUN_ID': run_id, 'GITHUB_RUN_ATTEMPT': '1', 'GITHUB_SHA': source_sha,
                           'OUT_DIR': str(chromium / 'src/out' / f'AegisAndroidDelivery-{run_id}-1')}
                    subprocess.run(['bash', str(browser / 'scripts/build-android.sh'),
                                    '--app-bundle', profile], env=env, check=True, capture_output=True, text=True)
                    self.assertEqual((Path(env['OUT_DIR']) / 'core-built').exists(), profile != 'release')
                    args = captured.read_text()
                    self.assertIn('--fail-on-unused-args', args.splitlines())
                    self.assertIn(f'android_channel = "{channel}"', args)
                    self.assertIn(f'aegis_android_access_product_channel = "{product}"', args)
                    self.assertNotIn('aegis_android_access_product_channel = "debug"', args)
                    self.assertEqual('host_cpu = "x64"' in args, expected)
                    self.assertIn(f'android_override_version_name = "{version}"', args)
                    self.assertIn(f'android_override_version_code = "{code}"', args)
                    self.assertNotIn('hidden-local-edit', args)
                    self.assertNotIn('android_static_analysis = false', args)

            for run_id, switch, diagnostic in (
                    ('45', 'TEST_SOURCE_DRIFT', 'Android App Bundle source changed during compilation.'),
                    ('46', 'TEST_ARGS_DRIFT', 'Android App Bundle GN arguments changed during compilation.'),
                    ('47', 'TEST_EFFECTIVE_DRIFT', 'aegis_android_internal_access_options = false')):
                drift_env = {**env, switch: '1', 'TEST_GN_ARGS': str(root / f'gn-{run_id}.txt'),
                             'GITHUB_RUN_ID': run_id,
                             'OUT_DIR': str(chromium / 'src/out' / f'AegisAndroidDelivery-{run_id}-1')}
                drift = subprocess.run(['bash', str(browser / 'scripts/build-android.sh'), '--app-bundle', 'alpha'],
                                       env=drift_env, capture_output=True, text=True)
                self.assertEqual(drift.returncode, 1, drift.stderr)
                self.assertIn(diagnostic, drift.stderr)

            verifier_path = 'apps/browser/scripts/verify-build-source.py'
            git('update-index', '--skip-worktree', verifier_path)
            with (checkout / verifier_path).open('a') as verifier_script:
                verifier_script.write('\n# hidden verifier change\n')
            busy_out = chromium / 'src/out/AegisAndroidDelivery-48-1'
            busy_env = {**env, 'TEST_GN_ARGS': str(root / 'gn-48.txt'), 'OUT_DIR': str(busy_out), 'GITHUB_RUN_ID': '48'}
            modified = subprocess.run(['bash', str(browser / 'scripts/build-android.sh'), '--app-bundle', 'alpha'],
                                      env=busy_env, capture_output=True, text=True)
            self.assertEqual(modified.returncode, 1, modified.stderr)
            self.assertIn('Android App Bundle source driver differs from the producer commit', modified.stderr)
            self.assertFalse(busy_out.exists())

    def test_compile_handoff_only_signs_verified_bytes_from_this_run(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            chromium = root / 'chromium'
            chromium.mkdir(mode=0o755)
            (chromium / '.aegis-cipd.lock').touch(mode=0o644)
            key = root / 'fixture.p12'
            key.touch()
            identity = {'sha': SHA, 'tree': TREE, 'version': '0.8.0', 'build': '1'}
            trees = {'chromium': 'd' * 40, 'v8': 'e' * 40}
            env = {'GITHUB_SHA': SHA, 'GITHUB_RUN_ID': '41', 'GITHUB_RUN_ATTEMPT': '1',
                   'RUNNER_NAME': 'fixture-runner', 'AEGIS_ANDROID_RELEASE_RUNNER_NAME': 'fixture-runner',
                   'CHROMIUM_ROOT': str(chromium), 'AEGIS_ANDROID_DELIVERY_SITE': str(chromium)}
            signing_env = {'AEGIS_ANDROID_CERT_SHA256': 'cd' * 32, 'AEGIS_ANDROID_KEYSTORE': str(key),
                           'AEGIS_ANDROID_KEY_ALIAS': 'fixture'}
            expected_out = chromium / 'src/out/AegisAndroidDelivery-41-1'
            original = expected_out / 'apks/ChromePublic.aab'
            output_file = root / 'job-output'
            alpha = simple('Package', 'Alpha', '0.8.0', '1')
            release_plan = simple('Package', 'Release', '0.8.0', '1')
            commands = []
            revoked = False
            store = mock.Mock()
            store.read.return_value = None
            job = {'run_id': 41, 'run_attempt': 1, 'head_sha': SHA, 'runner_id': 37}
            jobs = [
                {**job, 'id': 10, 'name': 'delivery / compile', 'status': 'completed', 'conclusion': 'success'},
                {**job, 'id': 11, 'name': 'delivery / package', 'status': 'in_progress'},
            ]

            def run(command, **kwargs):
                commands.append(command)
                if command[0] == 'bash':
                    args = kwargs['env']
                    out = chromium / 'src/out' / f"AegisAndroidDelivery-{args['GITHUB_RUN_ID']}-1"
                    self.assertEqual(args['OUT_DIR'], str(out))
                    self.assertEqual(args['AEGIS_ANDROID_VERSION_NAME'], '0.8.0')
                    self.assertEqual(args['AEGIS_ANDROID_VERSION_CODE'], '1')
                    self.assertNotIn('AEGIS_ANDROID_KEYSTORE', args)
                    self.assertEqual(list(out.iterdir()), [out / '.aegis-build-owner'])
                    apks = out / 'apks'
                    apks.mkdir(parents=True)
                    (out / '.aegis-build-owner').write_text(f"{args['GITHUB_RUN_ID']}\n{SHA}\n")
                    with zipfile.ZipFile(apks / 'ChromePublic.aab', 'w') as output:
                        output.writestr('BundleConfig.pb', b'fixture')
                    if command[-1] == 'release':
                        libraries = out / 'lib.unstripped'
                        libraries.mkdir()
                        (libraries / 'libfixture.so').write_bytes(b'native symbols')
                elif command[0] == 'jarsigner':
                    self.assertFalse(lease_active())
                    signed, unsigned = (Path(item) for item in command[-3:-1])
                    self.assertEqual(unsigned.name, 'unsigned.aab')
                    self.assertEqual(unsigned.parent, signed.parent)
                    self.assertFalse(unsigned.is_relative_to(chromium))
                    self.assertEqual(verify_manifest.call_args.args[1], unsigned)
                    signed.write_bytes(unsigned.read_bytes())
                elif command[0] == 'node':
                    self.assertEqual(command[-4:-1], ['--sha', SHA, '--package-phase'])
                    self.assertIn(command[-1], {'signing', 'recording'})
                    self.assertNotIn('AEGIS_ANDROID_STORE_PASSWORD', kwargs['env'])
                    self.assertNotIn('AEGIS_ANDROID_KEY_PASSWORD', kwargs['env'])
                    if revoked:
                        raise subprocess.CalledProcessError(1, command)
                else:
                    self.fail(command[0])
                return mock.Mock(returncode=0)

            with (mock.patch.dict('os.environ', env, clear=True), mock.patch.object(delivery, 'ROOT', root),
                  mock.patch.object(delivery, 'source_identity', return_value=identity) as read_source,
                  mock.patch.object(delivery, 'chromium_trees', return_value=trees),
                  mock.patch.object(delivery.release, '_store', return_value=store),
                  mock.patch.object(delivery.release, '_get_jobs', return_value=jobs) as get_jobs,
                  mock.patch.object(delivery.release, '_assert_current_release_source') as check_main,
                  mock.patch.object(delivery, 'verify_manifest_with_jar') as verify_manifest,
                  mock.patch.object(delivery.subprocess, 'run', side_effect=run),
                  mock.patch.object(delivery.verifier, 'certificate_sha256', return_value='cd' * 32),
                  self.retained_bundletool_fixture(chromium, root / 'private') as (lease, retained, bundletool, lease_active)):
                read_source.return_value = {**identity, 'sha': 'f' * 40}
                with self.assertRaisesRegex(ValueError, 'checkout differs'):
                    delivery.compile_bundle(alpha)
                self.assertEqual(commands, [])
                read_source.return_value = identity
                separate_tree = root / 'separate-source'
                separate_tree.mkdir()
                link = chromium / 'src'
                link.symlink_to(separate_tree, target_is_directory=True)
                with self.assertRaisesRegex(ValueError, 'physical Chromium source'):
                    delivery.compile_bundle(alpha)
                self.assertEqual(commands, [])
                link.unlink()
                link.mkdir(mode=0o755)
                with mock.patch.dict('os.environ', {'RUNNER_NAME': 'other-runner'}):
                    with self.assertRaisesRegex(ValueError, 'admitted runner'):
                        delivery.compile_bundle(alpha)
                self.assertEqual(commands, [])
                with (mock.patch.dict('os.environ', {'GITHUB_OUTPUT': str(output_file), 'ANDROID_DELIVERY_PLAN': json.dumps(alpha)}),
                      mock.patch.object(delivery, 'sys_argv', return_value='compile')):
                    delivery.main()
                outputs = dict(line.split('=', 1) for line in output_file.read_text().splitlines())
                handoff = json.loads(outputs['handoff'])
                self.assertRegex(outputs['producer_site'], '^[0-9a-f]{32}$')
                self.assertTrue((chromium / ('.aegis-producer-site-' + outputs['producer_site'])).is_dir())
                with self.assertRaisesRegex(ValueError, 'delivery run 41'):
                    delivery.site_locks.require_unreserved_checkout(chromium)
                reservation = delivery.current_reservation(chromium, original.parent.parent, '41', SHA, None, 'local')
                self.assertTrue(reservation.is_dir())
                self.assertEqual(handoff['source'], identity)
                self.assertEqual(handoff['trees'], trees)
                self.assertEqual(handoff['sha256'], {'unsigned.aab': archive.sha256(original)})
                store.read.assert_not_called()
                get_jobs.assert_not_called()

                with mock.patch.dict('os.environ', signing_env):
                    for changes in ({'runId': '40'}, {'attempt': '2'}, {'runner': 'wrong-runner'},
                                    {'source': {**identity, 'tree': '2' * 40}}, {'profile': 'beta'},
                                    {'trees': {**trees, 'v8': '3' * 40}}):
                        with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, 'compile handoff'):
                            delivery.sign_and_seal(alpha, {**handoff, **changes})
                    jobs[1]['runner_id'] = 49
                    with self.assertRaisesRegex(ValueError, 'same runner'):
                        delivery.sign_and_seal(alpha, handoff)
                    jobs[1]['runner_id'] = 37
                    jobs[0]['conclusion'] = 'failure'
                    with self.assertRaisesRegex(ValueError, 'Required job did not succeed'):
                        delivery.sign_and_seal(alpha, handoff)
                    jobs[0]['conclusion'] = 'success'
                    store.read.return_value = {'occupied': True}
                    with self.assertRaisesRegex(ValueError, 'versionCode is already recorded'):
                        delivery.sign_and_seal(alpha, handoff)
                    store.read.return_value = None
                    original_bytes = original.read_bytes()
                    original.write_bytes(b'different output')
                    with self.assertRaisesRegex(ValueError, 'asset digest mismatch'):
                        delivery.sign_and_seal(alpha, handoff)
                    original.write_bytes(original_bytes)
                    bundletool.assert_not_called()
                    stage_copy = bundletool.side_effect
                    for rejection in ('missing AAB tool seal', 'incomplete AAB tool seal'):
                        bundletool.side_effect = ValueError(rejection)
                        with self.subTest(rejection=rejection), self.assertRaisesRegex(ValueError, rejection):
                            delivery.sign_and_seal(alpha, handoff)
                    bundletool.side_effect = stage_copy
                    self.assertEqual(bundletool.call_count, 2)
                    verify_manifest.assert_not_called()
                    self.assertEqual([command[0] for command in commands], ['bash'])
                    check_main.side_effect = ValueError('Producer source is no longer current')
                    with self.assertRaisesRegex(ValueError, 'no longer current'):
                        delivery.sign_and_seal(alpha, handoff)
                    self.assertEqual([command[0] for command in commands], ['bash'])
                    self.assertFalse((root / '.artifacts/android-delivery/package.zip').exists())
                    check_main.side_effect = None
                    check_main.reset_mock()
                    for call in (lease, retained, bundletool, verify_manifest):
                        call.reset_mock()
                    # A change to the shared output after staging must never become the signed input.
                    def verify_staged(jar, aab, build, version):
                        self.assertEqual(jar, bundletool.call_args.args[1])
                        self.assertEqual(jar.read_bytes(), b'verified fixture bundletool')
                        self.assertEqual(jar.parent, aab.parent)
                        original.write_bytes(b'new output')

                    verify_manifest.side_effect = verify_staged
                    sealed = delivery.sign_and_seal(alpha, handoff)
                self.assertEqual((sealed['version'], sealed['build'], sealed['profile']), ('0.8.0', '1', 'alpha'))
                self.assertEqual(sealed['origin']['sourceSha'], SHA)
                self.assertEqual(sealed['origin']['sourceTree'], TREE)
                self.assertEqual(sealed['origin']['runId'], 41)
                signed = root / '.artifacts/android-delivery/unpacked/Aegis-0.8.0-1-android.aab'
                self.assertEqual(signed.read_bytes(), original_bytes)
                lease.assert_called_once_with(chromium, exclusive=False, inspect_git=False)
                retained.assert_called_once_with(chromium, expected_out, root / 'private')
                jar = bundletool.call_args.args[1]
                bundletool.assert_called_once()
                verify_manifest.assert_called_once_with(jar, mock.ANY, '1', '0.8.0')
                check_main.assert_called_once_with({'source': {'sha': SHA, 'tree': TREE}})

                release_root = root / 'release'
                release_root.mkdir()
                verify_manifest.side_effect = None
                get_jobs.return_value = [{**job, 'run_id': 42} for job in jobs]
                with (mock.patch.dict('os.environ', {'GITHUB_RUN_ID': '42'}),
                      mock.patch.object(delivery, 'ROOT', release_root)):
                    release_handoff = delivery.compile_bundle(release_plan)
                    with mock.patch.dict('os.environ', signing_env):
                        sealed = delivery.sign_and_seal(release_plan, release_handoff)
                    package = release_root / '.artifacts/android-delivery'
                    symbols = package / 'unpacked/Aegis-0.8.0-1-android.symbols.zip'
                    self.assertEqual(archive.sha256(symbols), release_handoff['sha256']['symbols.zip'])
                self.assertEqual(sealed['profile'], 'release')
                self.assertEqual([command[0] for command in commands], ['bash', 'jarsigner', 'bash', 'jarsigner'])

                pinned = {**alpha, 'package_source_sha': SHA}
                candidate = {'source': {'sha': SHA, 'tree': TREE}, 'version': '0.8.0', 'build': '1',
                             'profile': 'alpha', 'runId': 43, 'attempt': 1}
                pinned_root = root / 'pinned'
                pinned_root.mkdir()
                get_jobs.return_value = [{**job, 'run_id': 43} for job in jobs]
                env43 = {'GITHUB_RUN_ID': '43', 'ANDROID_DELIVERY_PLAN': json.dumps(pinned),
                         'AEGIS_ANDROID_PACKAGE_ADMISSION': json.dumps(candidate)}
                with (mock.patch.dict('os.environ', env43), mock.patch.object(delivery, 'ROOT', pinned_root)):
                    with mock.patch.dict('os.environ', {'AEGIS_ANDROID_PACKAGE_ADMISSION': '{}'}):
                        with self.assertRaisesRegex(ValueError, 'admission does not match'):
                            delivery.compile_bundle(pinned)
                    pinned_handoff = delivery.compile_bundle(pinned)
                    check_main.reset_mock()
                    with mock.patch.dict('os.environ', {**signing_env, 'AEGIS_ANDROID_STORE_PASSWORD': 'fixture-store',
                                                      'AEGIS_ANDROID_KEY_PASSWORD': 'fixture-key'}):
                        revoked = True
                        with self.assertRaises(subprocess.CalledProcessError):
                            delivery.sign_and_seal(pinned, pinned_handoff)
                        self.assertEqual([command[0] for command in commands[-2:]], ['bash', 'node'])
                        revoked = False
                        sealed = delivery.sign_and_seal(pinned, pinned_handoff)
                    check_main.assert_not_called()
                    store.require_newer_package_build.assert_called_with('0.8.0', '1')
                    self.assertEqual([command[0] for command in commands[-2:]], ['node', 'jarsigner'])
                    self.assertEqual(sealed['origin']['sourceSha'], SHA)
                    self.assertEqual(sealed['origin']['sourceTree'], TREE)
                    artifact = {'id': 77, 'digest': 'sha256:' + '11' * 32, 'name': 'android-package-43-1'}

                    def create(_kind, _key, payload, *, authorize_create):
                        authorize_create()
                        return payload

                    store.create.side_effect = create
                    recorded = delivery.record_package(sealed, artifact, 11, store, plan=pinned)
                    self.assertEqual(recorded['package_admission'], candidate)
                    self.assertEqual((commands[-1][0], commands[-1][-1]), ('node', 'recording'))
                    check_main.assert_not_called()

                isolated_root = root / 'isolated'
                isolated_root.mkdir()
                spool = root / 'shared'
                spool.mkdir()
                get_jobs.return_value = [
                    {**jobs[0], 'run_id': 44, 'runner_name': 'fixture-runner'},
                    {**jobs[1], 'run_id': 44, 'runner_name': 'fixture-signer', 'runner_id': 38,
                     'runner_group_name': 'fixture-signing', 'runner_group_id': 49},
                ]
                with (mock.patch.dict('os.environ', {'GITHUB_RUN_ID': '44', 'AEGIS_ANDROID_HANDOFF_ROOT': str(spool)}),
                      mock.patch.object(delivery, 'ROOT', isolated_root),
                      mock.patch.object(delivery, 'signer_assets', return_value=(root, root / 'bundletool.jar')),
                      mock.patch.object(delivery.signer_inputs, 'private_file', return_value=key),
                      mock.patch.object(delivery.signer_inputs, 'require_handoff_mount', return_value=['build-share', '/']) as require_mount):
                    handoff = delivery.compile_bundle(alpha)
                    self.assertGreaterEqual(require_mount.call_count, 3)
                    self.assertTrue(all(call == mock.call(spool, readonly=False) for call in require_mount.call_args_list))
                    transfer = spool / '44-1/unsigned.aab'
                    compiled = transfer.read_bytes()
                    with mock.patch.dict('os.environ', {**signing_env, 'CHROMIUM_ROOT': '/unmounted/linux',
                                                       'AEGIS_ANDROID_DELIVERY_SITE': '/unmounted/linux',
                                                       'RUNNER_NAME': 'fixture-signer',
                                                       'AEGIS_ANDROID_SIGNER_RUNNER_NAME': 'fixture-signer',
                                                       'AEGIS_ANDROID_SIGNER_RUNNER_GROUP': 'fixture-signing'}):
                        get_jobs.return_value[1]['runner_id'] = 37
                        with self.assertRaisesRegex(ValueError, 'separate admitted runners'):
                            delivery.sign_and_seal(alpha, handoff)
                        get_jobs.return_value[1]['runner_id'] = 38
                        get_jobs.return_value[1]['runner_group_name'] = 'Default'
                        with self.assertRaisesRegex(ValueError, 'admitted signing VM and runner group'):
                            delivery.sign_and_seal(alpha, handoff)
                        get_jobs.return_value[1]['runner_group_name'] = 'fixture-signing'
                        transfer.write_bytes(b'unexpected')
                        with self.assertRaisesRegex(ValueError, 'asset digest mismatch'):
                            delivery.sign_and_seal(alpha, handoff)
                        transfer.write_bytes(compiled)
                        self.assertEqual(commands[-1][0], 'bash')
                        sealed = delivery.sign_and_seal(alpha, handoff)
                        require_mount.assert_called_with(spool, readonly=True)
                    self.assertEqual(sealed['origin']['sourceTree'], TREE)
                    manifest = json.loads((isolated_root / '.artifacts/android-delivery/unpacked/android-manifest.json').read_bytes())
                    self.assertEqual(manifest['details']['build'], {'builderRunnerId': 37, 'signerRunnerId': 38,
                                      'trees': trees, 'unsignedAssetSha256': handoff['sha256']})

    def test_local_package_commands_stage_bundletool_through_current_site(self):
        snapshots = delivery.build_snapshots
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            group_tmp = root / 'group-tmp'
            previous_umask = os.umask(0o002)
            try:
                group_tmp.mkdir()
            finally:
                os.umask(previous_umask)
            self.assertEqual(stat.S_IMODE(group_tmp.stat().st_mode), 0o775)
            trusted_tmp = root / 'trusted-tmp'
            trusted_tmp.mkdir(mode=0o700)
            storage = root / 'private'
            storage.mkdir(mode=0o700)
            historical = root / 'build-view'
            site_id = 'a' * 32
            historical.mkdir(mode=0o755)
            (historical / 'src').mkdir(mode=0o755)
            (historical / (delivery.site_locks.COORDINATION_PREFIX + site_id)).mkdir(mode=0o700)
            (historical / '.aegis-cipd.lock').touch(mode=0o644)
            old_output = historical / 'src/out/AegisAndroidDelivery-41-1'
            job = storage / 'android-build-fixture'
            job.mkdir(mode=0o700)
            private_out = job / 'src/out' / old_output.name
            (private_out / 'apks').mkdir(parents=True)
            (private_out / '.aegis-build-owner').write_text(f'41\n{SHA}\n')
            sealed, _digest, origin = sealed_package(root)
            package_zip = root / 'download.zip'
            archive.zip_flat(sealed, package_zip)
            files = delivery.producer_files(private_out, 'release')
            aab_name, symbols_name = archive.asset_names(VERSION, BUILD)
            shutil.copyfile(sealed / aab_name, files['unsigned.aab'])
            shutil.copyfile(sealed / symbols_name, files['symbols.zip'])
            tool = job / snapshots.BUNDLETOOL_JAR
            tool.parent.mkdir(parents=True)
            tool.write_bytes(b'sealed fixture bundletool')
            tool.chmod(0o600)
            inputs = {'receiptKind': 'build-inputs', 'profile': 'aab', 'siteId': site_id,
                      'bundletoolSha256': archive.sha256(tool)}
            publication = {'site': str(historical), 'output': str(old_output), 'job': str(job),
                           'privateOutput': str(private_out), 'verified': inputs, 'jobName': job.name,
                           'siteId': site_id, 'outputName': old_output.name}
            proof = {'schemaVersion': 1, 'outputName': old_output.name, 'privateRoot': str(storage),
                     'jobName': job.name, 'retired': False, 'publication': publication}
            registry = snapshots.registry_path(historical, old_output, storage)
            snapshots.write_private_record(registry, publication)
            snapshots.write_private_provenance(historical, old_output, proof)
            site = historical.rename(root / 'current-view')
            self.assertFalse(historical.exists())

            identity = {'sha': SHA, 'tree': TREE, 'version': VERSION, 'build': BUILD}
            package = simple('Package', 'Release')
            trees = {'chromium': SHA, 'v8': TREE}
            handoff = {'repository': delivery.REPOSITORY, 'runId': '41', 'attempt': '1', 'runner': 'fixture',
                       'source': identity, 'operation': 'package', 'profile': 'release', 'trees': trees,
                       'sha256': {name: archive.sha256(path) for name, path in files.items()}}
            summary = root / 'summary'
            env = {'TMPDIR': str(group_tmp), 'ANDROID_DELIVERY_PLAN': json.dumps(package), 'CHROMIUM_ROOT': str(site),
                   'AEGIS_ANDROID_DELIVERY_SITE': str(site),
                   'AEGIS_ANDROID_PRIVATE_BUILD_ROOT': str(storage), 'GITHUB_RUN_ID': '41',
                   'GITHUB_RUN_ATTEMPT': '1', 'GITHUB_SHA': SHA, 'RUNNER_NAME': 'fixture',
                   'AEGIS_ANDROID_RELEASE_RUNNER_NAME': 'fixture', 'AEGIS_ANDROID_CERT_SHA256': 'cd' * 32,
                   'AEGIS_ANDROID_KEYSTORE': str(root / 'unused-key'), 'GITHUB_STEP_SUMMARY': str(summary),
                   'AEGIS_ANDROID_COMPILE_HANDOFF': json.dumps(handoff), 'AEGIS_ANDROID_PACKAGE_ARTIFACT_ID': '70',
                   'AEGIS_ANDROID_PACKAGE_ARTIFACT_DIGEST': archive.sha256(package_zip)}
            store = self._store()
            run = evidence()['package_run']
            package_job = run['jobs'][0]
            package_job.update(runner_id=1, runner_name='fixture')
            compile_job = {**package_job, 'id': 12, 'name': 'delivery / compile'}
            run['jobs'].append(compile_job)

            def admit_lease(path, fd):
                self.assertEqual(path, site)
                self.assertIsNotNone(fd)
                delivery.site_locks.check_site_lock(path, fd)
                return 'shared'

            def download(run_id, artifact_id, target, *, expected_digest):
                self.assertEqual((run_id, artifact_id, expected_digest),
                                 (41, 70, 'sha256:' + archive.sha256(package_zip)))
                self.assertEqual(stat.S_IMODE(target.parent.stat().st_mode), 0o700)
                shutil.copyfile(package_zip, target)

            def verify_staged(jar, aab, build, version):
                self.assertNotEqual(jar, tool)
                self.assertEqual(jar.read_bytes(), b'sealed fixture bundletool')
                self.assertEqual(stat.S_IMODE(jar.stat().st_mode), 0o600)
                self.assertEqual(stat.S_IMODE(jar.parent.stat().st_mode), 0o700)
                self.assertEqual((build, version), (BUILD, VERSION))

            with (mock.patch.dict(os.environ, env, clear=True),
                  mock.patch.object(tempfile, 'tempdir', None),
                  mock.patch.multiple(delivery, ROOT=root, source_identity=mock.Mock(return_value=identity),
                                      chromium_trees=mock.Mock(return_value=trees),
                                      require_package_runner=mock.Mock(return_value=(1, 1)),
                                      current_reservation=mock.Mock(return_value={'local': True})),
                  mock.patch.object(snapshots, 'site_lock_mode', side_effect=admit_lease) as inspect,
                  mock.patch.object(snapshots, 'validate_retained_seal', return_value=({}, (0, 0))) as verify_seal,
                  mock.patch.object(snapshots, 'validate_sealed_gcs'),
                  mock.patch.multiple(delivery.release, _assert_current_release_source=mock.Mock(),
                                      _store=mock.Mock(return_value=store), _get_run=mock.Mock(return_value=run),
                                      _get_jobs=mock.Mock(return_value=run['jobs']),
                                      download_package_artifact=mock.Mock(side_effect=download)),
                  mock.patch.object(delivery.verifier, 'certificate_sha256', return_value='cd' * 32) as certificate,
                  mock.patch.object(delivery, 'verify_manifest_with_jar', side_effect=verify_staged) as verify_manifest,
                  mock.patch.object(delivery, 'sign_bundle') as sign,
                  mock.patch.object(delivery, 'seal_package') as seal,
                  mock.patch.object(delivery.subprocess, 'run', side_effect=AssertionError('Unexpected subprocess'))):
                self.assertEqual(tempfile.gettempdir(), str(group_tmp))
                authorize = delivery.release._assert_current_release_source
                for command in ('package', 'record-package'):
                    with self.subTest(command=command), mock.patch.object(sys, 'argv', ['android-delivery.py', command]):
                        inspect.reset_mock()
                        verify_seal.reset_mock()
                        verify_manifest.reset_mock()
                        authorize.reset_mock()
                        delivery.main()
                        inspect.assert_called_once()
                        verify_seal.assert_called_with(job, inputs, recorded_site=historical, profile='aab')
                        verify_manifest.assert_called_once()
                        jar, aab, *_ = verify_manifest.call_args.args
                        self.assertEqual(jar.parent.parent, storage)
                        self.assertFalse(jar.parent.exists())
                        if command == 'package':
                            self.assertEqual(jar.parent, aab.parent)
                            sign.assert_called_once()
                            seal.assert_called_once()
                        else:
                            self.assertEqual(jar.parent, aab.parent.parent)
                            authorize.assert_called_once_with({'source': {'sha': SHA, 'tree': TREE}})
                            key = records.allocation(archive.APPLICATION_ID, VERSION, BUILD)
                            self.assertEqual(store.read('package', key)['origin'], origin)
                            expected = receipt.encode('release', VERSION, BUILD, 41, 41, 1, origin['manifestSha256'])
                            self.assertIn(expected, summary.read_text())

                output = site / 'src/out' / old_output.name
                self.public_owner_fixture(output)
                with (delivery.site_locks.chromium_site_lock(site, exclusive=True, inspect_git=False) as lease,
                      delivery.signer_inputs.open_directory(output.parent) as output_fd):
                    reservation = delivery.publish_reservation(site, output, 41, SHA, None, 'local',
                                                              output_fd=output_fd, lock_fd=lease)
                with (mock.patch.dict(os.environ, {'AEGIS_ANDROID_COMPILED_SITE': site_id}),
                      mock.patch.object(sys, 'argv', ['android-delivery.py', 'retire-producer-output'])):
                    delivery.main()
                self.assertFalse(output.exists() or job.exists() or reservation.exists())
                self.assertFalse(snapshots.private_provenance_path(site, output).exists())
                self.assertFalse(registry.exists() or registry.with_suffix('.retiring.json').exists())
                marker, = storage.glob(f'.aegis-private-volume-{site_id}-*')
                self.assertEqual(list(storage.iterdir()), [marker])
                offline_storage = storage.rename(root / 'offline-private')
                self.assertFalse(storage.exists())
                self.assertTrue((offline_storage / marker.name).is_dir())
                del os.environ['AEGIS_ANDROID_PRIVATE_BUILD_ROOT']

                recorded = store.read('package', key)
                verify_seal.reset_mock()
                verify_manifest.reset_mock()
                fetch = delivery.release.download_package_artifact
                with (mock.patch.dict(os.environ, {'GITHUB_RUN_ATTEMPT': '2'}),
                      mock.patch.object(sys, 'argv', ['android-delivery.py', 'record-package']),
                      mock.patch.object(store, 'create', wraps=store.create) as create):
                    for tmpdir, staging_root in ((trusted_tmp, trusted_tmp), (group_tmp, Path('/tmp').resolve())):
                        with (self.subTest(tmpdir=tmpdir.name),
                              mock.patch.dict(os.environ, {'TMPDIR': str(tmpdir)}),
                              mock.patch.object(tempfile, 'tempdir', None)):
                            self.assertEqual(tempfile.gettempdir(), str(tmpdir))
                            fetch.reset_mock()
                            certificate.reset_mock()
                            authorize.reset_mock()
                            delivery.main()
                            fetch.assert_called_once()
                            _, _, bundle = fetch.call_args.args
                            self.assertEqual(bundle.parent.parent, staging_root)
                            certificate.assert_called_once_with(bundle.parent / 'package' / aab_name)
                            self.assertFalse(bundle.parent.exists())
                            authorize.assert_called_once_with({'source': {'sha': SHA, 'tree': TREE}})
                            self.assertEqual(store.read('package', key), recorded)
                    self.assertEqual(summary.read_text().count(expected), 3)

                    with (mock.patch.dict(package_job, {'id': 13}),
                          self.assertRaisesRegex(ValueError, 'Existing package record does not match')):
                        delivery.main()
                    with (mock.patch.dict(os.environ, {
                            'ANDROID_DELIVERY_PLAN': json.dumps({**package, 'version': '7.2.1.339'})}),
                          self.assertRaisesRegex(ValueError, 'checked-out producer source and version')):
                        delivery.main()
                    with (mock.patch.object(delivery, 'source_identity', return_value={**identity, 'tree': 'e' * 40}),
                          self.assertRaisesRegex(ValueError, 'does not belong to the original producer')):
                        delivery.main()
                    with (mock.patch.object(store, 'read', return_value={
                            **recorded, 'origin': {**origin, 'manifestSha256': 'ef' * 32}}),
                          self.assertRaisesRegex(ValueError, 'Existing package record does not match')):
                        delivery.main()
                    with (mock.patch.dict(os.environ, {'RUNNER_NAME': 'other'}),
                          self.assertRaisesRegex(ValueError, 'same runner')):
                        delivery.main()
                    with (mock.patch.object(delivery.verifier, 'certificate_sha256', return_value='ef' * 32),
                          self.assertRaisesRegex(ValueError, 'pinned upload key')):
                        delivery.main()
                    with (mock.patch.object(delivery.release, '_assert_current_release_source',
                                            side_effect=ValueError('Publication source is no longer current main')),
                          self.assertRaisesRegex(ValueError, 'no longer current main')):
                        delivery.main()
                    with (mock.patch.object(store, 'read', side_effect=[recorded, None]),
                          self.assertRaisesRegex(ValueError, 'Existing package record is required')):
                        delivery.main()
                    create.assert_not_called()
                    verify_seal.assert_not_called()
                    verify_manifest.assert_not_called()
                    self.assertEqual(summary.read_text().count(expected), 3)

                    empty_store = self._store()
                    with (mock.patch.dict(os.environ, {'AEGIS_ANDROID_PRIVATE_BUILD_ROOT': str(storage)}),
                          mock.patch.object(delivery.release, '_store', return_value=empty_store),
                          self.assertRaisesRegex(ValueError, 'Cannot prove ownership of Android producer output')):
                        delivery.main()
                    self.assertIsNone(empty_store.read('package', key))
                    self.assertEqual(empty_store.api.commits, {})

                pinned_jar = root / 'signer-bundletool.jar'
                with (mock.patch.dict(os.environ, {'GITHUB_RUN_ATTEMPT': '2',
                                                   'AEGIS_ANDROID_SIGNER_RUNNER_NAME': 'fixture',
                                                   'AEGIS_ANDROID_SIGNER_RUNNER_GROUP': 'fixture-group',
                                                   'AEGIS_ANDROID_DELIVERY_SITE': '/unmounted/linux',
                                                   'CHROMIUM_ROOT': '/unmounted/linux'}),
                      mock.patch.dict(package_job, {'runner_group_name': 'fixture-group', 'runner_group_id': 1}),
                      mock.patch.object(sys, 'argv', ['android-delivery.py', 'record-package']),
                      mock.patch.object(delivery, 'signer_assets', return_value=(root, pinned_jar)),
                      mock.patch.object(delivery, 'verify_manifest_with_jar',
                                        side_effect=ValueError('Signer manifest verification failed')) as check):
                    with self.assertRaisesRegex(ValueError, 'Signer manifest verification failed'):
                        delivery.main()
                    check.assert_called_once_with(pinned_jar, mock.ANY, BUILD, VERSION)

    def test_registration_recovers_original_bytes_after_the_record_response_is_lost(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            site = root / 'chromium'
            site.mkdir(mode=0o755)
            (site / 'src').mkdir(mode=0o755)
            storage = root / 'private'
            sealed, digest, origin = sealed_package(root)
            plan = simple('Package', 'Release')
            package = root / 'package.zip'
            archive.zip_flat(sealed, package)
            outer = root / 'actions.zip'
            with zipfile.ZipFile(outer, 'x') as payload:
                payload.write(package, package.name)
            artifact = {'id': 70, 'name': 'android-package-41-1', 'expired': False,
                        'digest': 'sha256:' + archive.sha256(outer)}
            run = {**evidence()['package_run'], 'conclusion': 'failure'}
            jobs = run['jobs']
            jobs[0].update(runner_id=1, runner_name='fixture')
            jobs.append({**jobs[0], 'id': 12, 'name': 'delivery / compile'})
            store = self._store()
            key = records.allocation(archive.APPLICATION_ID, VERSION, BUILD)
            source = {'sha': SHA, 'tree': TREE, 'version': VERSION, 'build': BUILD}
            env = {'CHROMIUM_ROOT': str(site), 'AEGIS_ANDROID_DELIVERY_SITE': str(site),
                   'GITHUB_RUN_ID': '41', 'GITHUB_RUN_ATTEMPT': '1',
                   'GITHUB_SHA': SHA, 'RUNNER_NAME': 'fixture', 'AEGIS_ANDROID_CERT_SHA256': 'cd' * 32,
                   'AEGIS_ANDROID_PACKAGE_ARTIFACT_ID': '70',
                   'AEGIS_ANDROID_PACKAGE_ARTIFACT_DIGEST': archive.sha256(outer)}
            # The compile job created the registered site's lock before handing off.
            with delivery.site_locks.chromium_site_lock(site, exclusive=True, inspect_git=False):
                pass

            def download(artifact_id, path):
                self.assertFalse(lease_active())
                self.assertEqual(artifact_id, 70)
                shutil.copyfile(outer, path)

            def verify_staged(jar, aab, build, version):
                self.assertEqual(jar, bundletool.call_args.args[1])
                self.assertEqual(jar.read_bytes(), b'verified fixture bundletool')
                self.assertEqual(jar.parent, aab.parent.parent)

            create = store.create

            def lose_response(*args, **kwargs):
                create(*args, **kwargs)
                raise ValueError('Record response lost')

            with (mock.patch.dict('os.environ', env, clear=True),
                  mock.patch.object(delivery, 'source_identity', return_value=source),
                  mock.patch.object(delivery.release, '_get_run', return_value=run),
                  mock.patch.object(delivery.release, '_get_jobs', return_value=jobs),
                  mock.patch.object(delivery.release, '_api_items', return_value=[artifact]),
                  mock.patch.object(delivery.release, '_api', return_value={'sha': SHA, 'tree': {'sha': TREE}}),
                  mock.patch.object(delivery.release, '_download_actions_artifact_zip', side_effect=download) as fetch,
                  mock.patch.object(delivery.release, '_assert_current_release_source'),
                  mock.patch.object(delivery, 'verify_manifest_with_jar', side_effect=verify_staged) as manifest,
                  mock.patch.object(delivery.subprocess, 'run', side_effect=AssertionError('Unexpected subprocess')) as process,
                  mock.patch.object(delivery.verifier, 'certificate_sha256', return_value='cd' * 32) as certificate,
                  mock.patch.object(delivery, 'sign_and_seal') as sign,
                  mock.patch.object(delivery, 'compile_bundle') as build_bundle,
                  self.retained_bundletool_fixture(site, storage) as (lease, retained, bundletool, lease_active)):
                jobs[0]['conclusion'] = 'failure'
                with self.assertRaisesRegex(ValueError, 'Required job did not succeed'):
                    delivery.register_uploaded_package(plan, store)
                fetch.assert_not_called()
                jobs[0]['conclusion'] = 'success'
                artifact['id'] = 71
                with self.assertRaisesRegex(ValueError, 'missing or ambiguous'):
                    delivery.register_uploaded_package(plan, store)
                artifact['id'] = 70
                expected_digest = artifact['digest']
                artifact['digest'] = 'sha256:' + '00' * 32
                with self.assertRaisesRegex(ValueError, 'artifact digest differs'):
                    delivery.register_uploaded_package(plan, store)
                artifact['digest'] = expected_digest
                bundletool.assert_not_called()
                stage_copy = bundletool.side_effect
                for rejection in ('missing AAB tool seal', 'incomplete AAB tool seal'):
                    bundletool.side_effect = ValueError(rejection)
                    with self.subTest(rejection=rejection), self.assertRaisesRegex(ValueError, rejection):
                        delivery.register_uploaded_package(plan, store)
                    self.assertFalse(bundletool.call_args.args[1].parent.exists())
                bundletool.side_effect = stage_copy
                self.assertEqual(bundletool.call_count, 2)
                manifest.assert_not_called()
                certificate.assert_not_called()
                process.assert_not_called()
                self.assertIsNone(store.read('package', key))
                certificate.return_value = 'ef' * 32
                with self.assertRaisesRegex(ValueError, 'pinned upload key'):
                    delivery.register_uploaded_package(plan, store)
                manifest.assert_not_called()
                self.assertIsNone(store.read('package', key))
                certificate.return_value = 'cd' * 32
                for call in (lease, retained, bundletool):
                    call.reset_mock()
                with mock.patch.object(store, 'create', side_effect=lose_response):
                    with self.assertRaisesRegex(ValueError, 'Record response lost'):
                        delivery.register_uploaded_package(plan, store)
                self.assertEqual(lease.call_args_list, [mock.call(site, exclusive=False, inspect_git=False)] * 2)
                retained.assert_called_once_with(site, site / 'src/out/AegisAndroidDelivery-41-1', storage)
                bundletool.assert_called_once()
                manifest.assert_called_once_with(bundletool.call_args.args[1], mock.ANY, BUILD, VERSION)
                recorded = store.read('package', key)
                self.assertEqual(recorded['origin'], origin)
                self.assertEqual(recorded['artifact_id'], 70)
                self.assertEqual(recorded['package_job_id'], 11)
                for call in (lease, retained, bundletool, manifest, certificate):
                    call.reset_mock()
                with (mock.patch.dict('os.environ', {'GITHUB_RUN_ATTEMPT': '2'}),
                      mock.patch.object(store, 'create') as repeated_create):
                    run['conclusion'] = 'cancelled'
                    with self.assertRaisesRegex(ValueError, 'producer run identity'):
                        delivery.register_uploaded_package(plan, store)
                    run['conclusion'] = 'failure'
                    self.assertEqual(delivery.register_uploaded_package(plan, store), recorded)
                    certificate.assert_called_once()
                    unverified = root / 'unverified.zip'
                    unverified.write_bytes(b'unverified download')
                    with (mock.patch.object(delivery.release, '_download_actions_artifact_zip',
                                            side_effect=lambda _id, target: shutil.copyfile(unverified, target)),
                          self.assertRaisesRegex(ValueError, 'Downloaded package artifact digest differs')):
                        delivery.register_uploaded_package(plan, store)
                    repeated_create.assert_not_called()
                for call in (lease, retained, bundletool, manifest):
                    call.assert_not_called()
                with mock.patch.dict('os.environ', {'GITHUB_RUN_ID': '50'}):
                    upload = {**plan, 'operation': 'upload', 'package_run_id': '41', 'source_attempt': '1',
                              'manifest_sha256': digest}
                    imported = delivery.import_package(upload, store, root / 'imported')
                self.assertEqual(imported['source'], {'sha': SHA, 'tree': TREE, 'dirty': False})
                self.assertEqual(len(store.api.refs), 1)
                sign.assert_not_called()
                build_bundle.assert_not_called()

    def test_failed_compile_and_operator_vm_handoff_do_not_reserve_the_checkout(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            out = root / 'src/out/AegisAndroidDelivery-41-1'
            owner = self.public_owner_fixture(out)
            aab = self.private_bundle_fixture(root, out, with_bundle=False)
            identity = {'sha': SHA, 'version': VERSION, 'build': BUILD}
            producer = {'source': identity, 'runId': '41'}
            alpha = simple('Package', 'Alpha')
            initial_owner = owner.stat()
            with (mock.patch.object(delivery.subprocess, 'run'),
                  mock.patch.object(delivery, 'source_identity', return_value=identity),
                  mock.patch.dict(os.environ, {}, clear=True)):
                with self.assertRaisesRegex(ValueError, 'compile output is missing'):
                    delivery.compile_locked_bundle(alpha, producer, root, out, None, expected_identity=None)
                delivery.site_locks.require_unreserved_checkout(root)
                vm = {**alpha, 'signing_route': 'operator-vm'}
                with self.assertRaisesRegex(ValueError, 'requires a handoff spool'):
                    delivery.compile_locked_bundle(vm, producer, root, out, None, expected_identity=None)
                spool = root / 'shared'
                spool.mkdir()
                with zipfile.ZipFile(aab, 'x') as bundle:
                    bundle.writestr('BundleConfig.pb', b'fixture')
                mkdir = os.mkdir

                def fail_reservation(name, mode=0o777, *, dir_fd=None):
                    if Path(name).name.startswith(delivery.site_locks.RESERVATION_PREFIX):
                        raise OSError('disk full')
                    return mkdir(name, mode, dir_fd=dir_fd)

                with mock.patch.object(delivery, 'chromium_trees', return_value={'chromium': SHA, 'v8': TREE}):
                    with mock.patch.object(os, 'mkdir', side_effect=fail_reservation):
                        with self.assertRaisesRegex(OSError, 'disk full'):
                            delivery.compile_locked_bundle(alpha, producer, root, out, None, expected_identity=None)
                    with self.assertRaises(OSError):
                        delivery.compile_locked_bundle(alpha, producer, root, out, None,
                                                       expected_identity=None, outputs=root)
                    self.assertEqual(owner.read_text(), f'41\n{SHA}\n')
                    self.assertTrue(aab.is_file())
                    delivery.site_locks.require_unreserved_checkout(root)
                    with (mock.patch.dict(os.environ, {'AEGIS_ANDROID_HANDOFF_ROOT': str(spool)}),
                          mock.patch.object(delivery.signer_inputs, 'require_handoff_mount', return_value=['vm-share', '/'])):
                        handoff = delivery.compile_locked_bundle(vm, producer, root, out, None, expected_identity=None)
                self.assertEqual(archive.sha256(spool / '41-1/unsigned.aab'), handoff['sha256']['unsigned.aab'])
                self.assertEqual(list(out.iterdir()), [owner])
                self.assertTrue(os.path.samestat(initial_owner, owner.stat()))
                self.assertEqual(initial_owner.st_mtime_ns, owner.stat().st_mtime_ns)
                delivery.site_locks.require_unreserved_checkout(root)

    def test_replaced_signing_share_gets_no_files_or_reservation_markers(self):
        for phase in ('build', 'binding'):
            with self.subTest(phase=phase), tempfile.TemporaryDirectory() as temp:
                root = Path(temp).resolve()
                out = root / 'src/out/AegisAndroidDelivery-41-1'
                self.public_owner_fixture(out)
                self.private_bundle_fixture(root, out)
                shared = root / 'shared'
                shared.mkdir()
                identity = {'sha': SHA, 'version': VERSION, 'build': BUILD}
                producer = {'source': identity, 'runId': '41'}
                mkdir = os.mkdir

                def switch_share():
                    shared.rename(root / 'original')
                    mkdir(shared)
                    mkdir(shared / '41-1')

                def make_marker(path, mode=0o777, *, dir_fd=None):
                    if phase == 'binding' and Path(path).name.startswith('.aegis-handoff-binding-'):
                        switch_share()
                    return mkdir(path, mode, dir_fd=dir_fd)

                with (mock.patch.dict(os.environ, {'AEGIS_ANDROID_HANDOFF_ROOT': str(shared)}),
                      mock.patch.object(delivery.subprocess, 'run', side_effect=lambda *a, **kw: switch_share() if phase == 'build' else None),
                      mock.patch.object(delivery.signer_inputs, 'require_handoff_mount', return_value=['test-share', '/']),
                      mock.patch.object(delivery, 'source_identity', return_value=identity),
                      mock.patch.object(delivery, 'chromium_trees', return_value={'chromium': SHA, 'v8': TREE}),
                      mock.patch.object(os, 'mkdir', side_effect=make_marker),
                      mock.patch.object(os, 'fsync') as sync,
                      self.assertRaisesRegex(ValueError, 'signing handoff mount')):
                    delivery.compile_locked_bundle(simple('Package', 'Alpha'), producer, root, out, None, expected_identity=None)
                self.assertEqual(sync.call_count, 0 if phase == 'build' else 3)
                self.assertEqual(list(shared.iterdir()), [shared / '41-1'])
                self.assertEqual(list((shared / '41-1').iterdir()), [])
                self.assertIsNone(delivery.published_reservation(root, 41))
                self.assertEqual(list(out.parent.glob('.aegis-output-binding-*')), [])
                self.assertEqual(list((root / 'original').glob('.aegis-handoff-binding-*')), [])

    def test_compile_keeps_the_output_volume_that_produced_the_bundle(self):
        for shared in (False, True):
            with self.subTest(shared=shared), tempfile.TemporaryDirectory() as temp:
                site = Path(temp).resolve()
                out = site / 'src/out/AegisAndroidDelivery-41-1'
                self.public_owner_fixture(out)
                aab = self.private_bundle_fixture(site, out)
                share = site / 'shared'
                share.mkdir()
                env = {'AEGIS_ANDROID_HANDOFF_ROOT': str(share)} if shared else {}
                identity = {'sha': SHA, 'version': VERSION, 'build': BUILD}
                producer = {'source': identity, 'runId': '41'}
                original = site / 'original-out'

                def switch_output(_site):
                    # The producer and handoff hashes have already been computed.
                    out.parent.rename(original)
                    out.parent.mkdir()
                    return {'chromium': SHA, 'v8': TREE}

                with (mock.patch.dict(os.environ, env, clear=True),
                      mock.patch.object(delivery.subprocess, 'run'),
                      mock.patch.object(delivery, 'source_identity', return_value=identity),
                      mock.patch.object(delivery.signer_inputs, 'require_handoff_mount', return_value=['test-share', '/']),
                      mock.patch.object(delivery, 'chromium_trees', side_effect=switch_output),
                      self.assertRaisesRegex(ValueError, 'producer output mount')):
                    delivery.compile_locked_bundle(simple('Package', 'Alpha'), producer, site, out, None, expected_identity=None)
                self.assertIsNone(delivery.published_reservation(site, 41))
                self.assertEqual(list(out.parent.iterdir()), [])
                self.assertEqual(list(original.glob('.aegis-output-binding-*')), [])
                self.assertEqual(list(share.glob('.aegis-handoff-binding-*')), [])
                self.assertEqual(list((original / out.name).iterdir()), [original / out.name / '.aegis-build-owner'])
                self.assertTrue(aab.is_file())

    def test_compile_refuses_a_replaced_site_lock_on_both_handoff_routes(self):
        for route in ('local', 'operator-vm'):
            for phase in ('compile', 'trees', 'job-output'):
                with self.subTest(route=route, phase=phase), tempfile.TemporaryDirectory() as temp:
                    site = Path(temp).resolve()
                    out = site / 'src/out/AegisAndroidDelivery-41-1'
                    self.public_owner_fixture(out)
                    self.private_bundle_fixture(site, out)
                    share = site / 'shared'
                    share.mkdir()
                    env = {'AEGIS_ANDROID_HANDOFF_ROOT': str(share)} if route == 'operator-vm' else {}
                    identity = {'sha': SHA, 'version': VERSION, 'build': BUILD}
                    producer = {'source': identity, 'runId': '41'}
                    plan = {**simple('Package', 'Alpha'), 'signing_route': route}

                    def change(when):
                        if phase == when:
                            (site / '.aegis-cipd.lock').rename(site / 'previous-lock')
                            (site / '.aegis-cipd.lock').touch()

                    def trees(_):
                        change('trees')
                        return {'chromium': SHA, 'v8': TREE}

                    @contextmanager
                    def output_stream(_):
                        yield io.StringIO()
                        change('job-output')

                    output = mock.Mock(open=output_stream)
                    with (mock.patch.dict(os.environ, env, clear=True),
                          delivery.site_locks.chromium_site_lock(site, exclusive=True) as lock_fd,
                          mock.patch.object(delivery.subprocess, 'run', side_effect=lambda *a, **kw: change('compile')),
                          mock.patch.object(delivery, 'source_identity', return_value=identity),
                          mock.patch.object(delivery.signer_inputs, 'require_handoff_mount', return_value=['test-share', '/']),
                          mock.patch.object(delivery, 'chromium_trees', side_effect=trees) as read_trees,
                          self.assertRaisesRegex(ValueError, 'site lock changed')):
                        delivery.compile_locked_bundle(plan, producer, site, out, lock_fd,
                                                       expected_identity=None, outputs=output)
                    if phase == 'compile':
                        read_trees.assert_not_called()
                    self.assertIsNone(delivery.published_reservation(site, 41))

    def test_reservation_syncs_build_owner_and_bound_directories_before_publication(self):
        for shared, failure in ((False, None), (False, 'owner'), (True, None), (True, 'run'),
                                (True, 'output'), (True, 'handoff'), (True, 'coordination')):
            with self.subTest(shared=shared, failure=failure), tempfile.TemporaryDirectory() as temp:
                site = Path(temp).resolve()
                output = site / 'src/out/AegisAndroidDelivery-41-1'
                owner = self.public_owner_fixture(output)
                spool = site / 'shared/41-1'
                spool.mkdir(parents=True)
                handoff = spool / 'unsigned.aab'
                handoff.write_bytes(b'fixture')
                with (delivery.site_locks.chromium_site_lock(site, exclusive=True) as lock_fd,
                      delivery.signer_inputs.open_directory(output.parent) as output_fd,
                      delivery.signer_inputs.open_directory(spool.parent) as handoff_fd):
                    delivery.producer_site_id(site, lock_fd, create=True)
                    coordination = delivery.site_locks.site_coordination(site)
                    bound_spool = spool if shared else None
                    identity = 'b' * 64 if shared else 'local'
                    name = f'{delivery.site_locks.RESERVATION_PREFIX}41-{SHA}-{identity}-' + 'c' * 32
                    reservation = coordination / name
                    markers = delivery.volume_bindings(reservation, output, bound_spool)
                    paths = {owner: 'owner', output: 'run', output.parent: 'output', spool.parent: 'handoff',
                             coordination: 'coordination'}
                    calls = []

                    def sync(fd):
                        phase, = (phase for path, phase in paths.items() if os.path.samestat(os.fstat(fd), path.stat()))
                        calls.append(phase)
                        self.assertEqual(reservation.is_dir(), phase == 'coordination')
                        self.assertTrue(all(marker.is_dir() for marker in markers))
                        if phase == failure:
                            raise OSError(f'fixture {phase} fsync failure')

                    def publish():
                        return delivery.publish_reservation(site, output, 41, SHA, bound_spool, identity,
                                                            output_fd=output_fd, handoff_fd=handoff_fd, lock_fd=lock_fd)

                    expected = ['owner', 'run', 'output'] + (['handoff'] if shared else []) + ['coordination']
                    with (mock.patch.object(os, 'fsync', side_effect=sync),
                          mock.patch.object(delivery.secrets, 'token_hex', return_value='c' * 32)):
                        if failure is None:
                            self.assertEqual(publish(), reservation)
                        else:
                            with self.assertRaisesRegex(OSError, f'fixture {failure} fsync failure'):
                                publish()
                            expected = expected[:expected.index(failure) + 1]
                    self.assertEqual(calls, expected)
                    published = 'coordination' in expected
                    self.assertEqual(delivery.current_reservation(site, output, 41, SHA, bound_spool, identity),
                                     reservation if published else None)
                    self.assertEqual([marker.is_dir() for marker in markers], [published] * len(markers))
                    self.assertEqual(owner.read_text(), f'41\n{SHA}\n')
                    self.assertEqual(handoff.read_bytes(), b'fixture')

    def test_split_compile_flushes_staged_files_before_publishing_reservation(self):
        for failure in (None, 'unsigned.aab', 'symbols.zip', '.aegis-producer', 'slot'):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as temp:
                site = Path(temp).resolve()
                out = site / 'src/out/AegisAndroidDelivery-41-1'
                owner = self.public_owner_fixture(out)
                aab = self.private_bundle_fixture(site, out)
                private_out = aab.parent.parent
                library = private_out / 'lib.unstripped/libfixture.so'
                library.parent.mkdir()
                library.write_bytes(b'fixture symbols')
                share = site / 'share'
                share.mkdir()
                slot = share / '41-1'
                source = {'sha': SHA, 'version': VERSION, 'build': BUILD}
                producer = {'source': source, 'runId': '41'}
                with delivery.site_locks.chromium_site_lock(site, exclusive=True) as lock_fd:
                    delivery.producer_site_id(site, lock_fd, create=True)
                    coordination = delivery.site_locks.site_coordination(site)
                    staged = {slot / name: name for name in ('unsigned.aab', 'symbols.zip', '.aegis-producer')}
                    paths = {**staged, slot: 'slot', owner: 'owner', out: 'output run', out.parent: 'output parent',
                             share: 'spool parent', coordination: 'coordination'}
                    calls = []

                    def sync(fd):
                        path, = (path for path in paths if path.exists() and os.path.samestat(os.fstat(fd), path.stat()))
                        phase = paths[path]
                        calls.append(phase)
                        self.assertEqual(delivery.published_reservation(site, 41) is not None, phase == 'coordination')
                        if phase == 'unsigned.aab':
                            self.assertEqual(path.read_bytes(), aab.read_bytes())
                        elif phase == 'symbols.zip':
                            self.assertEqual(path.read_bytes(), (private_out / 'android-native-symbols.zip').read_bytes())
                        elif phase == '.aegis-producer':
                            self.assertEqual(path.read_text(), f'41\n{SHA}\n')
                        if phase == failure:
                            raise OSError(f'fixture {failure} fsync failure')

                    plan = simple('Package', 'Release')
                    with (mock.patch.dict(os.environ, {'AEGIS_ANDROID_HANDOFF_ROOT': str(share)}, clear=True),
                          mock.patch.object(delivery.subprocess, 'run'),
                          mock.patch.object(delivery, 'source_identity', return_value=source),
                          mock.patch.object(delivery, 'chromium_trees', return_value={'chromium': SHA, 'v8': TREE}),
                          mock.patch.object(delivery.signer_inputs, 'require_handoff_mount', return_value=['fixture', '/']),
                          mock.patch.object(os, 'fsync', side_effect=sync)):
                        expected = [*staged.values(), 'slot', 'owner', 'output run', 'output parent',
                                    'spool parent', 'coordination']
                        if failure is None:
                            handoff = delivery.compile_locked_bundle(plan, producer, site, out, lock_fd, expected_identity=None)
                            self.assertEqual(handoff['sha256'], {name: archive.sha256(slot / name)
                                                                for name in ('unsigned.aab', 'symbols.zip')})
                        else:
                            with self.assertRaises(OSError) as error:
                                delivery.compile_locked_bundle(plan, producer, site, out, lock_fd, expected_identity=None)
                            self.assertEqual(str(error.exception), f'fixture {failure} fsync failure')
                            expected = expected[:expected.index(failure) + 1]
                            self.assertIsNone(delivery.published_reservation(site, 41))
                            self.assertFalse(list(out.parent.glob('.aegis-output-binding-*')))
                            self.assertFalse(list(share.glob('.aegis-handoff-binding-*')))
                        self.assertEqual(calls, expected)

    def test_retirement_syncs_removed_run_entries_before_releasing_reservation(self):
        for shared, failure in ((False, None), (False, 'output'), (True, 'handoff'), (True, 'output')):
            with self.subTest(shared=shared, failure=failure), tempfile.TemporaryDirectory() as temp:
                site = Path(temp).resolve()
                output = site / 'src/out/AegisAndroidDelivery-41-1'
                self.public_owner_fixture(output)
                spool = site / 'share/41-1' if shared else None
                env = {'CHROMIUM_ROOT': str(site), 'GITHUB_RUN_ID': '41', 'GITHUB_SHA': SHA}
                runs = {'output': output}
                if shared:
                    spool.mkdir(parents=True)
                    (spool / '.aegis-producer').write_text(f'41\n{SHA}\n')
                    (spool / 'unsigned.aab').write_bytes(b'fixture')
                    env['AEGIS_ANDROID_HANDOFF_ROOT'] = str(spool.parent)
                    runs = {'handoff': spool, **runs}
                retiring = {phase: run.with_name(f'.{run.name}.retiring-{SHA}') for phase, run in runs.items()}
                plan = simple('Package', 'Alpha')
                record = {**plan, 'origin': {'runId': 41, 'attempt': 1, 'sourceSha': SHA, 'sourceTree': TREE}}
                with (mock.patch.dict(os.environ, env, clear=True),
                      mock.patch.object(delivery, 'source_identity', return_value={'sha': SHA, 'tree': TREE}),
                      mock.patch.object(delivery.release, '_store', return_value=mock.Mock(read=lambda *args: record)),
                      mock.patch.object(delivery.signer_inputs, 'require_handoff_mount', return_value=['fixture', '/'])):
                    with (delivery.site_locks.chromium_site_lock(site, exclusive=True) as lock_fd, ExitStack() as stack):
                        os.environ['AEGIS_ANDROID_COMPILED_SITE'] = delivery.producer_site_id(site, lock_fd, create=True)
                        output_fd = stack.enter_context(delivery.signer_inputs.open_directory(output.parent))
                        handoff_fd = stack.enter_context(delivery.signer_inputs.open_directory(spool.parent)) if shared else None
                        _, identity = delivery.producer_spool(41)
                        reservation = delivery.publish_reservation(site, output, 41, SHA, spool, identity,
                                                                   output_fd=output_fd, handoff_fd=handoff_fd, lock_fd=lock_fd)
                    bindings = delivery.volume_bindings(reservation, output, spool)
                    calls = []
                    cleanup = [step for phase in runs for step in (f'{phase} rename', f'{phase} contents')]

                    def sync(fd):
                        info = os.fstat(fd)
                        if os.path.samestat(info, reservation.parent.stat()):
                            self.assertFalse(reservation.exists())
                            self.assertTrue(all(not run.exists() for run in (*runs.values(), *retiring.values())))
                            if delivery.published_reservation(site, 41) is None:
                                self.assertFalse(any(marker.exists() for marker in bindings))
                                calls.append('final unlink')
                            else:
                                self.assertTrue(all(marker.is_dir() for marker in bindings))
                                calls.append('pending rename')
                            return
                        for phase, run in runs.items():
                            if retiring[phase].is_dir() and os.path.samestat(info, retiring[phase].stat()):
                                self.assertTrue(reservation.is_dir())
                                self.assertEqual([path.name for path in retiring[phase].iterdir()],
                                                 ['.aegis-producer' if phase == 'handoff' else '.aegis-build-owner'])
                                calls.append(f'{phase} contents')
                                return
                            if os.path.samestat(info, run.parent.stat()):
                                if retiring[phase].exists():
                                    self.assertTrue(reservation.is_dir())
                                    self.assertFalse(run.exists())
                                    calls.append(f'{phase} rename')
                                    return
                                if not reservation.is_dir():
                                    step = f'{phase} binding'
                                elif f'{phase} parent' in calls:
                                    step = f'{phase} witness'
                                else:
                                    step = f'{phase} parent'
                                calls.append(step)
                                if phase == failure and step == f'{phase} parent':
                                    raise OSError(f'fixture {phase} removal fsync failure')
                                return
                        self.fail('Unexpected directory sync')

                    with mock.patch.object(os, 'fsync', side_effect=sync):
                        if failure is not None:
                            with self.assertRaisesRegex(OSError, f'fixture {failure} removal fsync failure'):
                                delivery.retire_producer_output(plan)
                            self.assertTrue(reservation.is_dir())
                            self.assertTrue(all(marker.is_dir() for marker in bindings))
                            removed = [f'{phase} parent' for phase in list(runs)[:list(runs).index(failure) + 1]]
                            self.assertEqual(calls, cleanup + removed)
                            self.assertTrue(all(not run.exists() for run in (*runs.values(), *retiring.values())))
                            failure = None
                            calls.clear()
                            cleanup.clear()
                        delivery.retire_producer_output(plan)
                    binding_order = ['output', 'handoff'] if shared else ['output']
                    self.assertEqual(calls, [*cleanup, *(f'{phase} parent' for phase in runs),
                                             *(f'{phase} witness' for phase in binding_order), 'pending rename',
                                             *(f'{phase} binding' for phase in binding_order), 'final unlink'])
                    self.assertFalse(reservation.exists())
                    self.assertFalse(any(marker.exists() for marker in bindings))

    def test_public_cleanup_retries_after_the_active_name_is_gone(self):
        commands = ('retire-producer-output', 'recover-failed-compile')
        for command in commands:
            for survivors in (2, 1, 0):
                with self.subTest(command=command, survivors=survivors):
                    self.check_interrupted_binding_cleanup(command, survivors)

    def check_interrupted_binding_cleanup(self, command, survivors):
        with tempfile.TemporaryDirectory() as temp:
            site = Path(temp).resolve()
            output = site / 'src/out/AegisAndroidDelivery-41-1'
            owner = self.public_owner_fixture(output)
            slot = site / 'share/41-1'
            slot.mkdir(parents=True)
            (slot / '.aegis-producer').write_text(f'41\n{SHA}\n')
            output_file, spool_file = output / 'artifact', slot / 'unsigned.aab'
            for artifact in (output_file, spool_file):
                artifact.write_bytes(b'synthetic output')
            plan = simple('Package', 'Alpha')
            record = {**plan, 'origin': {'runId': 41, 'attempt': 1, 'sourceSha': SHA, 'sourceTree': TREE}}
            workflow = '.github/workflows/android-delivery.yml'
            repository = {'full_name': release.REPOSITORY, 'id': release.REPOSITORY_ID}
            run = {'id': 41, 'run_attempt': 1, 'head_sha': SHA, 'head_branch': 'main', 'status': 'completed',
                   'conclusion': 'failure', 'event': 'workflow_dispatch', 'path': workflow,
                   'repository': repository, 'head_repository': repository}
            job = {'id': 11, 'name': 'delivery / compile', 'run_id': 41, 'run_attempt': 1, 'head_sha': SHA,
                   'status': 'completed', 'conclusion': 'failure'}
            signer = {**job, 'id': 12, 'name': 'delivery / package', 'conclusion': 'skipped'}
            env = {'CHROMIUM_ROOT': str(site), 'GITHUB_RUN_ID': '41', 'GITHUB_SHA': SHA,
                   'AEGIS_ANDROID_HANDOFF_ROOT': str(slot.parent), 'ANDROID_DELIVERY_PLAN': json.dumps(plan)}
            with (mock.patch.dict(os.environ, env, clear=True), mock.patch.object(sys, 'argv', ['android-delivery.py', command]),
                  mock.patch.object(delivery, 'source_identity', return_value={'sha': SHA, 'tree': TREE}),
                  mock.patch.object(delivery.release, '_store', return_value=mock.Mock(read=lambda *args: record)),
                  mock.patch.object(delivery.release, '_get_run', return_value=run),
                  mock.patch.object(delivery.release, '_get_jobs', return_value=[job, signer]),
                  mock.patch.object(delivery.signer_inputs, 'require_handoff_mount', return_value=['fixture', '/'])):
                with (delivery.site_locks.chromium_site_lock(site, exclusive=True, inspect_git=False) as lease,
                      delivery.signer_inputs.open_directory(output.parent) as output_fd,
                      delivery.signer_inputs.open_directory(slot.parent) as handoff_fd):
                    os.environ['AEGIS_ANDROID_COMPILED_SITE'] = delivery.producer_site_id(site, lease, create=True)
                    _, identity = delivery.producer_spool(41)
                    reservation = delivery.publish_reservation(site, output, 41, SHA, slot, identity,
                                                               output_fd=output_fd, handoff_fd=handoff_fd, lock_fd=lease)
                bindings = delivery.volume_bindings(reservation, output, slot)
                sync = os.fsync
                cut_parent = (slot.parent, output.parent, reservation.parent)[survivors]

                def interrupt(fd):
                    sync(fd)
                    if (not reservation.exists() and os.path.samestat(os.fstat(fd), cut_parent.stat())
                            and sum(marker.exists() for marker in bindings) == survivors):
                        raise OSError('interrupted after durable active-name removal')

                with (mock.patch.object(os, 'fsync', side_effect=interrupt),
                      self.assertRaisesRegex(OSError, 'interrupted after durable active-name removal')):
                    delivery.main()
                self.assertFalse(reservation.exists())
                self.assertEqual(sum(marker.exists() for marker in bindings), survivors)
                with self.assertRaisesRegex(ValueError, 'delivery run 41'):
                    delivery.site_locks.require_unreserved_checkout(site)
                original_bindings = [marker.exists() for marker in bindings]
                other_command = 'recover-failed-compile' if command == 'retire-producer-output' else 'retire-producer-output'
                with (mock.patch.object(sys, 'argv', ['android-delivery.py', other_command]),
                      self.assertRaisesRegex(ValueError, 'pending for a different operation')):
                    delivery.main()
                with (mock.patch.dict(os.environ, {'AEGIS_ANDROID_HANDOFF_ROOT': ''}),
                      self.assertRaisesRegex(ValueError, 'producer output mount.*signing handoff mount')):
                    delivery.main()
                if command == 'recover-failed-compile':
                    with (mock.patch.dict(signer, {'conclusion': 'success'}),
                          self.assertRaisesRegex(ValueError, 'no signing handoff admitted')):
                        delivery.main()
                    owner.write_text(f'40\n{SHA}\n')
                    try:
                        with self.assertRaisesRegex(ValueError, 'prove ownership'):
                            delivery.main()
                    finally:
                        owner.write_text(f'41\n{SHA}\n')
                self.assertEqual([marker.exists() for marker in bindings], original_bindings)

                pending = delivery.published_reservation(site, 41)
                with self.assertRaisesRegex(ValueError, 'registered producer output mount'):
                    delivery.current_reservation(site, output, 41, SHA, slot, identity)
                duplicate = site / pending.name
                duplicate.mkdir()
                try:
                    with self.assertRaisesRegex(ValueError, 'Ambiguous reservations'):
                        delivery.main()
                finally:
                    duplicate.rmdir()
                self.assertEqual([marker.exists() for marker in bindings], original_bindings)

                if survivors == 2:
                    output_witness, = output.parent.glob('.aegis-delivery-volume-*')
                    for entry in (output_witness, bindings[1]):
                        original_entry = entry.rename(site / 'original-entry')
                        entry.symlink_to(original_entry, target_is_directory=True)
                        try:
                            with self.assertRaisesRegex(ValueError, 'producer output mount.*signing handoff mount'):
                                delivery.main()
                            self.assertTrue(bindings[0].is_dir())
                        finally:
                            entry.unlink()
                            original_entry.rename(entry)

                # Keep the same reported mount label and replace one physical view at a time.
                for parent in (output.parent, slot.parent):
                    original_view = parent.rename(site / 'original-volume')
                    parent.mkdir()
                    try:
                        with self.assertRaisesRegex(ValueError, 'producer output mount.*signing handoff mount'):
                            delivery.main()
                        self.assertEqual(list(parent.iterdir()), [])
                    finally:
                        parent.rmdir()
                        original_view.rename(parent)
                    self.assertEqual([marker.exists() for marker in bindings], original_bindings)

                if survivors == 1:
                    # Re-expose the durable contents with new directory inodes.
                    for role, parent in (('output', output.parent), ('handoff', slot.parent)):
                        previous = parent.rename(site / f'previous-{role}')
                        shutil.copytree(previous, parent)
                        self.assertFalse(os.path.samefile(parent, previous))

                if survivors == 0:
                    synced_bindings = []

                    def fail_final_sync(fd):
                        for marker in bindings:
                            if os.path.samestat(os.fstat(fd), marker.parent.stat()):
                                synced_bindings.append(marker)
                        if (not pending.exists() and os.path.samestat(os.fstat(fd), pending.parent.stat())):
                            raise OSError('interrupted final unlink sync')
                        sync(fd)

                    with (mock.patch.object(os, 'fsync', side_effect=fail_final_sync),
                          self.assertRaisesRegex(OSError, 'interrupted final unlink sync')):
                        delivery.main()
                    self.assertEqual(synced_bindings, bindings)
                    self.assertFalse(pending.exists())
                    synced_roots = []

                    def track_absent_retry_sync(fd):
                        for root in (site, pending.parent):
                            if os.path.samestat(os.fstat(fd), root.stat()):
                                synced_roots.append(root)
                        sync(fd)

                    with mock.patch.object(os, 'fsync', side_effect=track_absent_retry_sync):
                        delivery.main()
                    self.assertEqual(synced_roots, [site, pending.parent])

                delivery.main()
                delivery.main()
                delivery.site_locks.require_unreserved_checkout(site)
                self.assertFalse(any(marker.exists() for marker in bindings))
                if command == 'recover-failed-compile':
                    self.assertEqual(owner.read_text(), f'41\n{SHA}\n')
                    for artifact in (output_file, spool_file):
                        self.assertEqual(artifact.read_bytes(), b'synthetic output')
                else:
                    self.assertFalse(output.exists() or slot.exists())

    def test_retirement_keeps_the_reservation_when_a_volume_changes_during_cleanup(self):
        for replaced in ('output', 'share'):
            with self.subTest(replaced=replaced), tempfile.TemporaryDirectory() as temp:
                site = Path(temp).resolve()
                out = site / 'src/out/AegisAndroidDelivery-41-1'
                out.mkdir(parents=True)
                (out / '.aegis-build-owner').write_text(f'41\n{SHA}\n')
                share = site / 'shared'
                slot = share / '41-1'
                slot.mkdir(parents=True)
                (slot / '.aegis-producer').write_text(f'41\n{SHA}\n')
                (slot / 'unsigned.aab').write_bytes(b'fixture')
                plan = simple('Package', 'Alpha')
                record = {**plan, 'origin': {'runId': 41, 'attempt': 1, 'sourceSha': SHA, 'sourceTree': TREE}}
                env = {'CHROMIUM_ROOT': str(site), 'GITHUB_RUN_ID': '41', 'GITHUB_SHA': SHA,
                       'AEGIS_ANDROID_HANDOFF_ROOT': str(share)}
                original = delivery.remove_recorded_output
                volume = out.parent if replaced == 'output' else share
                retained = site / 'original-volume'

                def switch(path, *args, **kwargs):
                    if path.parent == volume:
                        volume.rename(retained)
                        volume.mkdir()
                    return original(path, *args, **kwargs)

                with (mock.patch.dict(os.environ, env, clear=True),
                      mock.patch.object(delivery, 'source_identity', return_value={'sha': SHA, 'tree': TREE}),
                      mock.patch.object(delivery.release, '_store', return_value=mock.Mock(read=lambda *args: record)),
                      mock.patch.object(delivery.signer_inputs, 'require_handoff_mount', return_value=['test-share', '/'])):
                    (site / '.aegis-cipd.lock').touch()
                    _, spool_identity = delivery.producer_spool(41)
                    with (delivery.signer_inputs.open_directory(out.parent) as output_fd,
                          delivery.signer_inputs.open_directory(share) as handoff_fd):
                        reservation = delivery.publish_reservation(site, out, 41, SHA, slot, spool_identity,
                                                                   output_fd=output_fd, handoff_fd=handoff_fd)
                    with (mock.patch.object(delivery, 'remove_recorded_output', side_effect=switch),
                          self.assertRaises((OSError, ValueError))):
                        delivery.retire_producer_output(plan)
                    self.assertTrue(reservation.is_dir())
                    self.assertEqual(list(volume.iterdir()), [])
                    volume.rmdir()
                    retained.rename(volume)
                    delivery.retire_producer_output(plan)
                    self.assertFalse(reservation.exists() or slot.exists() or out.exists())

    def test_retirement_retries_use_the_compiling_site(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            site, other = root / 'producer', root / 'replacement'
            output = site / 'src/out/AegisAndroidDelivery-41-1'
            output.mkdir(parents=True)
            other.mkdir()
            (output / '.aegis-build-owner').write_text(f'41\n{SHA}\n')
            with (delivery.site_locks.chromium_site_lock(site, exclusive=True) as lock,
                  delivery.signer_inputs.open_directory(output.parent) as directory):
                identity = delivery.producer_site_id(site, lock, create=True)
                reservation = delivery.publish_reservation(site, output, 41, SHA, None, 'local',
                                                           output_fd=directory, lock_fd=lock)
            plan = simple('Package', 'Alpha')
            record = {**plan, 'origin': {'runId': 41, 'attempt': 1, 'sourceSha': SHA, 'sourceTree': TREE}}
            env = {'GITHUB_RUN_ID': '41', 'GITHUB_SHA': SHA, 'CHROMIUM_ROOT': str(other),
                   'AEGIS_ANDROID_COMPILED_SITE': identity}
            with (mock.patch.dict(os.environ, env, clear=True),
                  mock.patch.object(delivery, 'source_identity', return_value={'sha': SHA, 'tree': TREE}),
                  mock.patch.object(delivery.release, '_store', return_value=mock.Mock(read=lambda *args: record))):
                with self.assertRaisesRegex(ValueError, 'existing Chromium lock'):
                    delivery.retire_producer_output(plan)
                self.assertEqual(list(other.iterdir()), [])
                with delivery.site_locks.chromium_site_lock(other, exclusive=True) as lock:
                    self.assertNotEqual(identity, delivery.producer_site_id(other, lock, create=True))
                with self.assertRaisesRegex(ValueError, 'original Android producer site'):
                    delivery.retire_producer_output(plan)
                self.assertTrue(reservation.is_dir() and output.is_dir())
                with mock.patch.dict(os.environ, {'CHROMIUM_ROOT': str(site)}):
                    delivery.retire_producer_output(plan)
                    delivery.retire_producer_output(plan)
                    self.assertFalse(reservation.exists() or output.exists())
                with self.assertRaisesRegex(ValueError, 'original Android producer site'):
                    delivery.retire_producer_output(plan)

    def test_legacy_reservation_permissions_precede_output_and_spool_cleanup(self):
        for sticky in (False, True):
            with self.subTest(sticky=sticky), tempfile.TemporaryDirectory() as directory:
                site = Path(directory).resolve()
                output = site / 'src/out/AegisAndroidDelivery-41-1'
                slot = site / 'share/41-1'
                output.mkdir(parents=True)
                slot.mkdir(parents=True)
                (output / '.aegis-build-owner').write_text(f'41\n{SHA}\n')
                (slot / '.aegis-producer').write_text(f'41\n{SHA}\n')
                (output / 'artifact').write_bytes(b'output must survive')
                (slot / 'unsigned.aab').write_bytes(b'spool must survive')
                current_plan = simple('Package', 'Alpha')
                record = {**current_plan, 'origin': {'runId': 41, 'attempt': 1, 'sourceSha': SHA, 'sourceTree': TREE}}
                env = {'CHROMIUM_ROOT': str(site), 'GITHUB_RUN_ID': '41', 'GITHUB_SHA': SHA,
                       'AEGIS_ANDROID_HANDOFF_ROOT': str(slot.parent)}
                with (mock.patch.dict(os.environ, env, clear=True),
                      mock.patch.object(delivery, 'source_identity', return_value={'sha': SHA, 'tree': TREE}),
                      mock.patch.object(delivery.release, '_store', return_value=mock.Mock(read=lambda *args: record)),
                      mock.patch.object(delivery.signer_inputs, 'require_handoff_mount', return_value=['fixture', '/'])):
                    with (delivery.site_locks.chromium_site_lock(site, exclusive=True) as lease,
                          delivery.signer_inputs.open_directory(output.parent) as output_fd,
                          delivery.signer_inputs.open_directory(slot.parent) as handoff_fd):
                        _, identity = delivery.producer_spool(41)
                        reservation = delivery.publish_reservation(site, output, 41, SHA, slot, identity,
                                                                   output_fd=output_fd, handoff_fd=handoff_fd, lock_fd=lease)
                    # Old runners published the exact same reservation at the root.
                    reservation = reservation.rename(site / reservation.name)
                    if sticky:
                        site.chmod(0o1777)
                    with (mock.patch.object(delivery.os, 'access', return_value=sticky),
                          mock.patch.object(delivery.os, 'geteuid', return_value=site.stat().st_uid + 10000),
                          self.assertRaisesRegex(ValueError, 'administrator migration required')):
                        delivery.retire_producer_output(current_plan)
                    self.assertEqual((output / 'artifact').read_bytes(), b'output must survive')
                    self.assertEqual((slot / 'unsigned.aab').read_bytes(), b'spool must survive')
                    self.assertTrue(reservation.is_dir())
                    # Model the administrator's name-preserving move under the lease.
                    with delivery.site_locks.chromium_site_lock(site, exclusive=True):
                        reservation = reservation.rename(delivery.site_locks.site_coordination(site) / reservation.name)
                    delivery.retire_producer_output(current_plan)
                    self.assertFalse(output.exists() or slot.exists() or reservation.exists())

    @contextmanager
    def private_retirement_fixture(self, *, legacy_reservation=False):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            site, storage = root / 'site', root / 'private'
            output = site / 'src/out/AegisAndroidDelivery-41-1'
            slot = site / 'share/41-1'
            output.mkdir(parents=True)
            slot.mkdir(parents=True)
            storage.mkdir(mode=0o700)
            job = storage / 'android-build-41'
            private_output = job / 'src/out' / output.name
            private_output.mkdir(parents=True)
            job.chmod(0o700)
            for path, marker in ((output, '.aegis-build-owner'), (private_output, '.aegis-build-owner'),
                                 (slot, '.aegis-producer')):
                (path / marker).write_text(f'41\n{SHA}\n')
                (path / 'artifact').write_bytes(b'retained artifact')
            current_plan = simple('Package', 'Alpha')
            record = {**current_plan, 'origin': {'runId': 41, 'attempt': 1, 'sourceSha': SHA, 'sourceTree': TREE}}
            env = {'CHROMIUM_ROOT': str(site), 'GITHUB_RUN_ID': '41', 'GITHUB_SHA': SHA,
                   'AEGIS_ANDROID_HANDOFF_ROOT': str(slot.parent)}
            with (mock.patch.dict(os.environ, env, clear=True),
                  mock.patch.object(delivery, 'source_identity', return_value={'sha': SHA, 'tree': TREE}),
                  mock.patch.object(delivery.release, '_store', return_value=mock.Mock(read=lambda *args: record)),
                  mock.patch.object(delivery.signer_inputs, 'require_handoff_mount', return_value=['fixture', '/'])):
                with (delivery.site_locks.chromium_site_lock(site, exclusive=True) as lease,
                      delivery.signer_inputs.open_directory(output.parent) as output_fd,
                      delivery.signer_inputs.open_directory(slot.parent) as handoff_fd):
                    site_id = delivery.producer_site_id(site, lease, create=True)
                    delivery.build_snapshots.record_snapshot(site, output, job, {'productCommit': SHA})
                    _, identity = delivery.producer_spool(41)
                    reservation = delivery.publish_reservation(site, output, 41, SHA, slot, identity,
                                                               output_fd=output_fd, handoff_fd=handoff_fd, lock_fd=lease)
                    if legacy_reservation:
                        reservation = reservation.rename(site / reservation.name)
                os.environ['AEGIS_ANDROID_COMPILED_SITE'] = site_id
                yield site, storage, output, slot, reservation, current_plan

    def test_private_retirement_requires_the_root_even_after_interrupted_cleanup(self):
        with self.private_retirement_fixture() as (site, storage, output, slot, reservation, current_plan):
            rmdir = os.rmdir

            def interrupt_reservation(name, *args, **kwargs):
                if str(name).startswith(delivery.site_locks.RESERVATION_PREFIX + '41-cleanup-retire-'):
                    raise InterruptedError('before removing the pending reservation')
                return rmdir(name, *args, **kwargs)

            faults = ((shutil, 'rmtree', OSError('private interrupted')),
                      (delivery, 'remove_recorded_output', OSError('public interrupted')),
                      (os, 'rmdir', interrupt_reservation))
            for module, method, failure in faults:
                with self.subTest(method=method):
                    with self.assertRaisesRegex(ValueError, 'Restore AEGIS_ANDROID_PRIVATE_BUILD_ROOT'):
                        delivery.retire_producer_output(current_plan)
                    self.assertTrue(reservation.is_dir())
                    self.assertEqual((output / 'artifact').read_bytes(), b'retained artifact')
                    self.assertEqual((slot / 'artifact').read_bytes(), b'retained artifact')
                    if method == 'rmdir':
                        # Private cleanup is complete, while both public volumes still hold the run.
                        original = storage.rename(storage.with_name('original-private'))
                        storage.mkdir(mode=0o700)
                        with (mock.patch.dict(os.environ, {'AEGIS_ANDROID_PRIVATE_BUILD_ROOT': str(storage)}),
                              self.assertRaisesRegex(ValueError, 'original private storage volume')):
                            delivery.retire_producer_output(current_plan)
                        self.assertTrue(reservation.is_dir() and output.is_dir() and slot.is_dir())
                        self.assertEqual(list(storage.iterdir()), [])
                        storage.rmdir()
                        original.rename(storage)
                    with (mock.patch.dict(os.environ, {'AEGIS_ANDROID_PRIVATE_BUILD_ROOT': str(storage)}),
                          mock.patch.object(module, method, side_effect=failure), self.assertRaises(OSError)):
                        delivery.retire_producer_output(current_plan)
            self.assertFalse(reservation.exists())
            pending = delivery.published_reservation(site, 41)
            self.assertTrue(pending.is_dir())
            with self.assertRaisesRegex(ValueError, 'delivery run 41'):
                delivery.site_locks.require_unreserved_checkout(site)
            with self.assertRaisesRegex(ValueError, 'Restore AEGIS_ANDROID_PRIVATE_BUILD_ROOT'):
                delivery.retire_producer_output(current_plan)
            with mock.patch.dict(os.environ, {'AEGIS_ANDROID_PRIVATE_BUILD_ROOT': str(storage)}):
                original = storage.rename(storage.with_name('original-private'))
                storage.mkdir(mode=0o700)
                with self.assertRaisesRegex(ValueError, 'original private storage volume'):
                    delivery.retire_producer_output(current_plan)
                self.assertTrue(pending.is_dir())
                self.assertEqual(list(storage.iterdir()), [])
                storage.rmdir()
                original.rename(storage)
                delivery.retire_producer_output(current_plan)
                delivery.retire_producer_output(current_plan)
            self.assertFalse(output.exists() or slot.exists() or pending.exists())
            witness, = storage.glob('.aegis-private-volume-*')
            self.assertEqual(list(storage.iterdir()), [witness])

    def test_private_retirement_keeps_proof_until_the_reservation_removal_is_durable(self):
        for rollback in (False, True):
            with (self.subTest(rollback=rollback), self.private_retirement_fixture(legacy_reservation=rollback)
                  as (site, storage, output, slot, reservation, current_plan)):
                proof = delivery.build_snapshots.private_provenance_path(site, output)
                roots = delivery.site_locks.site_reservation_roots(site)
                fsync, rmdir = os.fsync, os.rmdir
                pending_names = []

                def remember_pending(name, *args, **kwargs):
                    if str(name).startswith(delivery.site_locks.RESERVATION_PREFIX + '41-cleanup-retire-'):
                        pending_names.append(reservation.with_name(name))
                    return rmdir(name, *args, **kwargs)

                def fail_reservation_sync(fd):
                    if pending_names and os.path.samestat(os.fstat(fd), reservation.parent.stat()):
                        self.assertFalse(pending_names[-1].exists())
                        self.assertTrue(proof.is_file())
                        raise InterruptedError('reservation removal sync interrupted')
                    fsync(fd)

                with (mock.patch.dict(os.environ, {'AEGIS_ANDROID_PRIVATE_BUILD_ROOT': str(storage)}),
                      mock.patch.object(os, 'rmdir', side_effect=remember_pending),
                      mock.patch.object(os, 'fsync', side_effect=fail_reservation_sync),
                      self.assertRaisesRegex(InterruptedError, 'reservation removal sync interrupted')):
                    delivery.retire_producer_output(current_plan)
                self.assertIsNone(delivery.published_reservation(site, 41))
                self.assertFalse(output.exists() or slot.exists())
                saved_proof = proof.read_bytes()
                if rollback:
                    # Model the unsynced reservation rmdir rolling back on restart.
                    pending_names[0].mkdir(mode=0o700)
                with self.assertRaisesRegex(ValueError, 'Restore AEGIS_ANDROID_PRIVATE_BUILD_ROOT'):
                    delivery.retire_producer_output(current_plan)
                self.assertEqual(proof.read_bytes(), saved_proof)
                confirmed_roots = []
                finish = delivery.build_snapshots.finish_private_retirement

                def remember_sync(fd):
                    if delivery.published_reservation(site, 41) is None:
                        confirmed_roots.extend(root for root in roots if os.path.samestat(os.fstat(fd), root.stat()))
                    fsync(fd)

                def finish_after_sync(*args, **kwargs):
                    self.assertIsNone(delivery.published_reservation(site, 41))
                    self.assertEqual(proof.read_bytes(), saved_proof)
                    self.assertIn(reservation.parent, confirmed_roots)
                    if not rollback:
                        self.assertTrue(all(root in confirmed_roots for root in roots))
                    finish(*args, **kwargs)

                with mock.patch.dict(os.environ, {'AEGIS_ANDROID_PRIVATE_BUILD_ROOT': str(storage)}):
                    with (mock.patch.object(os, 'fsync', side_effect=remember_sync),
                          mock.patch.object(delivery.build_snapshots, 'finish_private_retirement', side_effect=finish_after_sync) as complete):
                        delivery.retire_producer_output(current_plan)
                    complete.assert_called_once()
                    delivery.retire_producer_output(current_plan)
                self.assertFalse(proof.exists())
                delivery.site_locks.require_unreserved_checkout(site)

    def test_old_pending_private_retirement_requires_a_verifiable_legacy_record(self):
        with self.private_retirement_fixture() as (site, storage, output, slot, reservation, current_plan):
            snapshots = delivery.build_snapshots
            old_proof = snapshots.private_retirement_preflight(site, output, storage)
            proof_path = snapshots.private_provenance_path(site, output)
            rmdir = os.rmdir

            def interrupt_pending(name, *args, **kwargs):
                if str(name).startswith(delivery.site_locks.RESERVATION_PREFIX + '41-cleanup-retire-'):
                    raise InterruptedError('before pending reservation removal')
                return rmdir(name, *args, **kwargs)

            with mock.patch.dict(os.environ, {'AEGIS_ANDROID_PRIVATE_BUILD_ROOT': str(storage)}):
                with mock.patch.object(os, 'rmdir', side_effect=interrupt_pending), self.assertRaises(InterruptedError):
                    delivery.retire_producer_output(current_plan)
                pending = delivery.published_reservation(site, 41)
                witnesses = {role: next(parent.glob('.aegis-delivery-volume-*')).name.removeprefix('.aegis-delivery-volume-')
                             for role, parent in (('output', output.parent), ('handoff', slot.parent))}
                site_id = os.environ['AEGIS_ANDROID_COMPILED_SITE']
                digest = snapshots.receipt_digest([reservation.name, site_id, reservation.parent.name, 'retire', witnesses])
                pending = pending.rename(pending.with_name(pending.name.rsplit('-', 1)[0] + '-' + digest))
                witness, = storage.glob('.aegis-private-volume-*')
                witness.rmdir()
                proof_path.unlink()

                # Old pending names predate the private witness in the cleanup digest.
                with self.assertRaisesRegex(ValueError, 'Cannot verify private retirement'):
                    delivery.retire_producer_output(current_plan)
                self.assertTrue(pending.is_dir())

                snapshots.write_private_provenance(site, output, {**old_proof, 'retired': True})
                with self.assertRaisesRegex(ValueError, 'original private storage for legacy retirement'):
                    delivery.retire_producer_output(current_plan)
                self.assertTrue(pending.is_dir())
                ticket = snapshots.registry_path(site, output, storage).with_suffix('.retiring.json')
                snapshots.write_private_record(ticket, {**old_proof['publication'],
                                                        'retirement': {'runId': '41', 'productCommit': SHA}})
                delivery.retire_producer_output(current_plan)
                self.assertFalse(ticket.exists() or proof_path.exists() or pending.exists())

    @unittest.skipUnless(sys.platform.startswith('linux') and os.geteuid() == 0,
                         'isolated Linux fixture requires real builder/admin UIDs')
    def test_real_uid_legacy_reservation_refuses_cleanup_then_retries_after_admin_migration(self):
        with tempfile.TemporaryDirectory() as directory:
            site = Path(directory).resolve()
            site.chmod(0o1777)
            output = site / 'src/out/AegisAndroidDelivery-41-1'
            slot = site / 'share/41-1'
            output.mkdir(parents=True)
            slot.mkdir(parents=True)
            for path, marker in ((output, '.aegis-build-owner'), (slot, '.aegis-producer')):
                (path / marker).write_text(f'41\n{SHA}\n')
                (path / 'artifact').write_bytes(b'retain before administrator migration')
            for folder, directories, files in os.walk(site):
                os.chown(folder, 24002, 24002)
                for name in files:
                    os.chown(Path(folder) / name, 24002, 24002)
            os.chown(site, 0, 0)
            os.chown(site / 'src', 24001, 24001)
            site.chmod(0o1777)
            coordination = site / ('.aegis-producer-site-' + 'a' * 32)
            coordination.mkdir(mode=0o755)
            os.chown(coordination, 24002, 24002)
            lock = site / '.aegis-cipd.lock'
            lock.touch(mode=0o666)
            lock.chmod(0o666)
            registration = site / '.aegis-android-site.json'
            registration.write_text(json.dumps({'schemaVersion': 1, 'siteId': 'a' * 32,
                                                'syncUid': 24001, 'buildUid': 24002,
                                                'coordinationInode': coordination.stat().st_ino,
                                                'lockInode': lock.stat().st_ino}))
            registration.chmod(0o644)
            current_plan = simple('Package', 'Alpha')
            record = {**current_plan, 'origin': {'runId': 41, 'attempt': 1, 'sourceSha': SHA, 'sourceTree': TREE}}
            env = {'CHROMIUM_ROOT': str(site), 'GITHUB_RUN_ID': '41', 'GITHUB_SHA': SHA,
                   'AEGIS_ANDROID_COMPILED_SITE': 'a' * 32, 'AEGIS_ANDROID_HANDOFF_ROOT': str(slot.parent)}
            with (mock.patch.dict(os.environ, env, clear=True),
                  mock.patch.object(delivery, 'source_identity', return_value={'sha': SHA, 'tree': TREE}),
                  mock.patch.object(delivery.release, '_store', return_value=mock.Mock(read=lambda *args: record)),
                  mock.patch.object(delivery.signer_inputs, 'require_handoff_mount', return_value=['fixture', '/'])):
                with (delivery.site_locks.chromium_site_lock(site, exclusive=True) as lease,
                      delivery.signer_inputs.open_directory(output.parent) as output_fd,
                      delivery.signer_inputs.open_directory(slot.parent) as handoff_fd):
                    _, identity = delivery.producer_spool(41)
                    reservation = delivery.publish_reservation(site, output, 41, SHA, slot, identity,
                                                               output_fd=output_fd, handoff_fd=handoff_fd, lock_fd=lease)
                    reservation = reservation.rename(site / reservation.name)
                self.assertEqual(reservation.stat().st_uid, 0)

                def builder_retry(expect_refusal):
                    child = os.fork()
                    if child == 0:
                        try:
                            os.setgroups([])
                            os.setgid(24002)
                            os.setuid(24002)
                            if expect_refusal:
                                with self.assertRaisesRegex(ValueError, 'administrator migration required'):
                                    delivery.retire_producer_output(current_plan)
                                for path in (output, slot):
                                    self.assertEqual((path / 'artifact').read_bytes(), b'retain before administrator migration')
                                self.assertTrue(reservation.is_dir())
                            else:
                                delivery.retire_producer_output(current_plan)
                                delivery.retire_producer_output(current_plan)
                        except BaseException:
                            import traceback
                            traceback.print_exc()
                            os._exit(1)
                        os._exit(0)
                    self.assertEqual(os.waitstatus_to_exitcode(os.waitpid(child, 0)[1]), 0)

                builder_retry(True)
                with delivery.site_locks.chromium_site_lock(site, exclusive=True):
                    reservation = reservation.rename(coordination / reservation.name)
                    os.chown(reservation, 24002, 24002)
                builder_retry(False)
                self.assertFalse(output.exists() or slot.exists() or reservation.exists())

    def test_legacy_retirement_survives_removing_its_last_output_marker(self):
        with tempfile.TemporaryDirectory() as temp:
            site = Path(temp).resolve()
            output = site / 'src/out/AegisAndroidDelivery-41-1'
            output.mkdir(parents=True)
            (output / '.aegis-producer').write_text(f'41\n{SHA}\n')
            retiring = output.with_name(f'.{output.name}.retiring-{SHA}')
            plan = simple('Package', 'Alpha')
            run = evidence()['package_run']
            package = {**run['jobs'][0], 'runner_id': 37}
            jobs = [package, {**package, 'id': 10, 'name': 'delivery / compile'}]
            record = {**plan, 'package_job_id': package['id'], 'origin': {'runId': 41, 'attempt': 1, 'sourceSha': SHA, 'sourceTree': TREE}}
            env = {'CHROMIUM_ROOT': str(site), 'GITHUB_RUN_ID': '41', 'GITHUB_SHA': SHA}
            rmdir = os.rmdir

            def interrupt_empty_directory(name, **kwargs):
                if name == retiring.name:
                    self.assertEqual(list(retiring.iterdir()), [])
                    raise InterruptedError('after removing the last ownership marker')
                return rmdir(name, **kwargs)

            with (mock.patch.dict(os.environ, env, clear=True),
                  mock.patch.object(delivery, 'source_identity', return_value={'sha': SHA, 'tree': TREE}),
                  mock.patch.object(delivery.release, '_get_run', return_value=run),
                  mock.patch.object(delivery.release, '_get_jobs', return_value=jobs),
                  mock.patch.object(delivery.release, '_store', return_value=mock.Mock(read=lambda *args: record))):
                # A shared route needs positive evidence from the original
                # signing slot. A missing or empty share preserves the output.
                package['runner_id'] = 38
                shared = site / 'empty-share'
                shared.mkdir()
                with self.assertRaisesRegex(ValueError, 'original Android signing route'):
                    delivery.retire_producer_output(plan)
                with (mock.patch.dict(os.environ, {'AEGIS_ANDROID_HANDOFF_ROOT': str(shared)}),
                      mock.patch.object(delivery.signer_inputs, 'require_handoff_mount', return_value=['fixture-share', '/']),
                      self.assertRaisesRegex(ValueError, 'original legacy Android signing handoff')):
                    delivery.retire_producer_output(plan)
                self.assertTrue((output / '.aegis-producer').is_file())
                self.assertFalse(list(output.parent.glob('.aegis-legacy-retirement-*')))
                # The successful local-route fixture has one original runner.
                package['runner_id'] = jobs[1]['runner_id']
                with mock.patch.object(os, 'rmdir', side_effect=interrupt_empty_directory), self.assertRaises(InterruptedError):
                    delivery.retire_producer_output(plan)
                with self.assertRaisesRegex(ValueError, 'delivery run 41'):
                    delivery.site_locks.require_unreserved_checkout(site)
                retained = output.parent.rename(site / 'retained-output-volume')
                retiring.mkdir(parents=True)
                with self.assertRaisesRegex(ValueError, 'legacy retirement'):
                    delivery.retire_producer_output(plan)
                self.assertTrue(retiring.is_dir())
                retiring.rmdir()
                output.parent.rmdir()
                retained.rename(output.parent)
                delivery.retire_producer_output(plan)
                delivery.retire_producer_output(plan)
                self.assertFalse(output.exists() or retiring.exists())
                delivery.site_locks.require_unreserved_checkout(site)

    def test_legacy_split_signer_retires_only_the_recorded_slot(self):
        with tempfile.TemporaryDirectory() as temp:
            site = Path(temp).resolve()
            output = site / 'src/out/AegisAndroidDelivery-41-1'
            slot = site / 'share/41-1'
            output.mkdir(parents=True)
            slot.mkdir(parents=True)
            (output / '.aegis-producer').write_text(f'41\n{SHA}\n')
            (slot / '.aegis-producer').write_text(f'49\n{SHA}\n')
            plan = simple('Package', 'Alpha')
            run = evidence()['package_run']
            signer = {**run['jobs'][0], 'runner_id': 38}
            jobs = [signer, {**signer, 'id': 10, 'name': 'delivery / compile', 'runner_id': 37}]
            record = {**plan, 'package_job_id': signer['id'],
                      'origin': {'runId': 41, 'attempt': 1, 'sourceSha': SHA, 'sourceTree': TREE}}
            env = {'GITHUB_RUN_ID': '41', 'GITHUB_SHA': SHA, 'CHROMIUM_ROOT': str(site),
                   'AEGIS_ANDROID_HANDOFF_ROOT': str(slot.parent)}
            with (mock.patch.dict(os.environ, env, clear=True), mock.patch.object(delivery.release, '_get_run', return_value=run),
                  mock.patch.object(delivery.release, '_get_jobs', return_value=jobs),
                  mock.patch.object(delivery.signer_inputs, 'require_handoff_mount', return_value=['fixture-share', '/']),
                  mock.patch.object(delivery, 'source_identity', return_value={'sha': SHA, 'tree': TREE,
                                                                             'version': VERSION, 'build': BUILD}),
                  mock.patch.object(delivery.release, '_store', return_value=mock.Mock(read=lambda *args: record))):
                with self.assertRaisesRegex(ValueError, 'prove ownership'):
                    delivery.retire_producer_output(plan)
                self.assertTrue(output.is_dir() and slot.is_dir())
                self.assertFalse(list(output.parent.glob('.aegis-legacy-retirement-*')))
                (slot / '.aegis-producer').write_text((output / '.aegis-producer').read_text())
                with (mock.patch.dict(os.environ, {'AEGIS_ANDROID_RETIRE_SOURCE': str(site)}),
                      mock.patch.object(delivery, 'git_output', return_value=str(site)),
                      mock.patch.object(delivery.site_locks, 'chromium_site_lock',
                                        wraps=delivery.site_locks.chromium_site_lock) as lock):
                    delivery.retire_producer_output(plan)
                    delivery.source_identity.assert_called_with(site, retiring_original=True)
                    lock.assert_called_once_with(site, exclusive=True, wait_seconds=300, create=False, inspect_git=False)
                delivery.retire_producer_output(plan)
                self.assertFalse(output.exists() or slot.exists())

    def test_legacy_retirement_preserves_a_spool_after_the_output_was_removed(self):
        with tempfile.TemporaryDirectory() as temp:
            site = Path(temp).resolve()
            (site / 'src/out').mkdir(parents=True)
            (site / '.aegis-cipd.lock').touch()
            share = site / 'share'
            slot = share / '41-1'
            slot.mkdir(parents=True)
            (slot / '.aegis-producer').write_text(f'41\n{SHA}\n')
            (slot / 'unsigned.aab').write_bytes(b'legacy fixture')
            plan = simple('Package', 'Alpha')
            record = {**plan, 'origin': {'runId': 41, 'attempt': 1, 'sourceSha': SHA, 'sourceTree': TREE}}
            env = {'CHROMIUM_ROOT': str(site), 'GITHUB_RUN_ID': '41', 'GITHUB_SHA': SHA,
                   'AEGIS_ANDROID_HANDOFF_ROOT': str(share)}
            with (mock.patch.dict(os.environ, env, clear=True),
                  mock.patch.object(delivery, 'source_identity', return_value={'sha': SHA, 'tree': TREE}),
                  mock.patch.object(delivery.release, '_store', return_value=mock.Mock(read=lambda *args: record)),
                  mock.patch.object(delivery.signer_inputs, 'require_handoff_mount', return_value=['test-share', '/']),
                  self.assertRaisesRegex(ValueError, 'Reconcile the original signing handoff')):
                delivery.retire_producer_output(plan)
            self.assertEqual((slot / 'unsigned.aab').read_bytes(), b'legacy fixture')

    @unittest.skipUnless(os.name == 'posix', 'POSIX process termination and site lock')
    def test_interrupted_compile_can_release_only_an_unadmitted_handoff(self):
        with tempfile.TemporaryDirectory() as temp:
            site = Path(temp).resolve()
            out = site / 'src/out/AegisAndroidDelivery-41-1'
            owner = self.public_owner_fixture(out)
            aab = self.private_bundle_fixture(site, out)
            digest = archive.sha256(aab)
            plan = simple('Package', 'Alpha')
            identity = {'sha': SHA, 'version': VERSION, 'build': BUILD}
            producer = {'source': identity, 'runId': '41'}
            prefix = delivery.site_locks.RESERVATION_PREFIX + '41-'
            workflow = '.github/workflows/android-delivery.yml'
            repository = {'full_name': release.REPOSITORY, 'id': release.REPOSITORY_ID}
            run = {'id': 41, 'run_attempt': 1, 'head_sha': SHA, 'head_branch': 'main', 'status': 'completed',
                   'conclusion': 'failure', 'event': 'workflow_dispatch', 'path': workflow,
                   'repository': repository, 'head_repository': repository}
            job = {'id': 11, 'name': 'delivery / compile', 'run_id': 41, 'run_attempt': 1, 'head_sha': SHA,
                   'status': 'completed', 'conclusion': 'failure'}
            original_mkdir = os.mkdir
            for committed in (False, True):
                outputs = site / f'job-output-{committed}'
                def interrupt(name, mode=0o777, *, dir_fd=None):
                    if not Path(name).name.startswith(prefix):
                        return original_mkdir(name, mode, dir_fd=dir_fd)
                    if committed:
                        original_mkdir(name, mode, dir_fd=dir_fd)
                    os.kill(os.getpid(), signal.SIGKILL)

                with self.subTest(committed=committed), mock.patch.dict(os.environ, {'CHROMIUM_ROOT': str(site)}, clear=True):
                    pid = os.fork()
                    if pid == 0:
                        try:
                            with (delivery.site_locks.chromium_site_lock(site, exclusive=True) as fd,
                                  mock.patch.object(delivery.subprocess, 'run'), mock.patch.object(os, 'mkdir', interrupt),
                                  mock.patch.object(delivery, 'source_identity', return_value=identity),
                                  mock.patch.object(delivery, 'chromium_trees', return_value={'chromium': SHA, 'v8': TREE})):
                                delivery.compile_locked_bundle(plan, producer, site, out, fd,
                                                               expected_identity=None, outputs=outputs)
                        finally:
                            os._exit(1)
                    self.assertEqual(os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]), -signal.SIGKILL)
                    emitted = dict(line.split('=', 1) for line in outputs.read_text().splitlines())
                    self.assertEqual(json.loads(emitted['handoff'])['sha256']['unsigned.aab'], digest)
                    self.assertRegex(emitted['producer_site'], '^[0-9a-f]{32}$')
                    reservations = list(delivery.site_locks.site_coordination(site).glob(prefix + '*'))
                    self.assertEqual(len(reservations), int(committed))
                    signer = {**job, 'id': 12, 'name': 'delivery / package', 'conclusion': 'cancelled',
                              'runner_id': None, 'runner_name': None, 'steps': []}
                    with (mock.patch.object(delivery.release, '_get_run', return_value=run),
                          mock.patch.object(delivery.release, '_get_jobs', return_value=[job, signer])):
                        other = site / 'other-checkout'
                        other.mkdir(exist_ok=True)
                        wrong_lock = other / '.aegis-cipd.lock'
                        with mock.patch.dict(os.environ, {'CHROMIUM_ROOT': str(other)}):
                            with self.assertRaisesRegex(ValueError, 'registered producer site'):
                                delivery.recover_failed_compile(41)
                            self.assertFalse(wrong_lock.exists())
                            wrong_lock.touch()
                            try:
                                with self.assertRaisesRegex(ValueError, 'prove ownership'):
                                    delivery.recover_failed_compile(41)
                            finally:
                                wrong_lock.unlink()
                        if committed:
                            reservation, = reservations
                            with self.assertRaisesRegex(ValueError, 'delivery run 41'):
                                delivery.site_locks.require_unreserved_checkout(site)
                            with mock.patch.dict(job, {'conclusion': 'success'}):
                                with self.assertRaisesRegex(ValueError, 'failed compile'):
                                    delivery.recover_failed_compile(41)
                                self.assertTrue(reservation.is_dir())
                            with mock.patch.dict(signer, {'runner_id': 37, 'runner_name': 'assigned-signer'}):
                                with self.assertRaisesRegex(ValueError, 'no signing handoff admitted'):
                                    delivery.recover_failed_compile(41)
                                self.assertTrue(reservation.is_dir())
                            # A remount can preserve the files and change inode numbers.
                            before = out.parent.rename(site / 'old-output-view')
                            shutil.copytree(before, out.parent)
                            self.assertFalse(os.path.samefile(before, out.parent))
                        with mock.patch.object(delivery.site_locks, 'chromium_site_lock',
                                               wraps=delivery.site_locks.chromium_site_lock) as lock:
                            delivery.recover_failed_compile(41)
                        lock.assert_called_once_with(site, exclusive=True, wait_seconds=300,
                                                     create=False, inspect_git=False)
                    with delivery.site_locks.chromium_site_lock(site, exclusive=True):
                        delivery.site_locks.require_unreserved_checkout(site)
                    self.assertEqual(owner.read_text(), f'41\n{SHA}\n')
                    self.assertEqual(archive.sha256(aab), digest)

    @unittest.skipUnless(os.name == 'posix', 'POSIX Chromium site lock')
    def test_retirement_can_outwait_a_concurrent_tool_inventory(self):
        import fcntl

        with tempfile.TemporaryDirectory() as temp:
            site = Path(temp)
            lock = site / '.aegis-cipd.lock'
            with lock.open('w+') as reader:
                fcntl.flock(reader, fcntl.LOCK_SH)
                with self.assertRaises(BlockingIOError), delivery.site_locks.chromium_site_lock(site, exclusive=True):
                    self.fail('normal exclusive access should be nonblocking')
                with mock.patch.object(delivery.site_locks.time, 'sleep', side_effect=lambda _: fcntl.flock(reader, fcntl.LOCK_UN)) as pause:
                    with delivery.site_locks.chromium_site_lock(site, exclusive=True, wait_seconds=300) as lease:
                        self.assertTrue(os.path.samestat(os.fstat(lease), lock.stat()))
                    pause.assert_called_once()

    def test_only_recorded_producer_output_is_retired(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            _, digest, origin = sealed_package(root)
            pending = {'origin': origin, 'version': VERSION, 'build': BUILD,
                       'profile': 'release', 'manifestSha256': digest}
            plan = simple('Package', 'Release')
            output = root / 'src/out/AegisAndroidDelivery-41-1'
            other = output.with_name('AegisAndroidDelivery-40-1')
            output.mkdir(parents=True)
            other.mkdir()
            marker = output / '.aegis-producer'
            marker.write_text(f'40\n{SHA}\n')
            store = self._store()
            env = {'CHROMIUM_ROOT': temp, 'GITHUB_RUN_ID': '41', 'GITHUB_RUN_ATTEMPT': '1', 'GITHUB_SHA': SHA}
            with (mock.patch.dict('os.environ', env), mock.patch.object(delivery, 'ROOT', root),
                  mock.patch.object(delivery, 'source_identity', return_value={'sha': SHA, 'tree': TREE}),
                  mock.patch.object(delivery.release, '_assert_current_release_source'),
                  mock.patch.object(delivery.release, '_store', return_value=store)):
                with self.assertRaisesRegex(ValueError, 'until the sealed artifact is recorded'):
                    delivery.retire_producer_output(plan)
                artifact = {'id': 70, 'digest': 'sha256:' + '11' * 32, 'name': 'android-package-41-1'}
                delivery.record_package(pending, artifact, 11, store)
                with self.assertRaisesRegex(ValueError, 'prove ownership'):
                    delivery.retire_producer_output(plan)
                self.assertTrue(output.exists())
                marker.write_text(f'41\n{SHA}\n')
                marker = marker.rename(output / '.aegis-build-owner')
                (root / '.aegis-cipd.lock').touch()
                with delivery.signer_inputs.open_directory(output.parent) as output_fd:
                    reservation = delivery.publish_reservation(root, output, 41, SHA, None, 'local', output_fd=output_fd)
                # Model a non-recursive site bind: same site and lock, different
                # src/out view, with neither the producer nor its marker visible.
                visible = output.parent
                original_view = visible.rename(root / 'original-out')
                visible.mkdir()
                try:
                    with self.assertRaisesRegex(ValueError, 'delivery run 41'):
                        delivery.site_locks.require_unreserved_checkout(root)
                    with self.assertRaisesRegex(ValueError, 'producer output mount'):
                        delivery.retire_producer_output(plan)
                    self.assertTrue(reservation.is_dir())
                finally:
                    visible.rmdir()
                    original_view.rename(visible)
                # An empty mountpoint cannot prove that the signing VM's spool is empty.
                spool = root / 'shared'
                spool.mkdir()
                with (mock.patch.dict(os.environ, {'AEGIS_ANDROID_HANDOFF_ROOT': str(spool)}),
                      mock.patch.object(delivery.signer_inputs, 'require_handoff_mount',
                                        side_effect=ValueError('missing writable mount')) as mount):
                    with self.assertRaisesRegex(ValueError, 'missing writable mount'):
                        delivery.retire_producer_output(plan)
                    mount.assert_called_once_with(spool, readonly=False)
                    self.assertTrue(marker.is_file())
                    self.assertTrue(reservation.is_dir())
                with (mock.patch.dict(os.environ, {'AEGIS_ANDROID_HANDOFF_ROOT': str(spool)}),
                      mock.patch.object(delivery.signer_inputs, 'require_handoff_mount', return_value=['sign-share', '/']) as mount):
                    slot, mount_identity = delivery.producer_spool(41)
                    with (delivery.site_locks.chromium_site_lock(root, exclusive=True, inspect_git=False) as lease,
                          mock.patch.object(delivery, 'producer_spool', return_value=(None, 'local')),
                          delivery.retirement_mounts(root, output, 41, lease) as mounts,
                          delivery.release_reservation(root, output, 41, SHA, 'recover', lease, mounts)):
                        pass
                    with (delivery.signer_inputs.open_directory(spool) as root_fd,
                          delivery.signer_inputs.open_directory(output.parent) as output_fd):
                        reservation = delivery.publish_reservation(root, output, 41, SHA, slot, mount_identity,
                                                                   output_fd=output_fd, handoff_fd=root_fd)
                    slot.mkdir()
                    (slot / '.aegis-producer').write_text(marker.read_text())
                    (slot / 'unsigned.aab').write_bytes(b'unmodified')
                    for configured, share in (('', 'sign-share'), (str(spool), 'another-share')):
                        mount.return_value = [share, '/']
                        with mock.patch.dict(os.environ, {'AEGIS_ANDROID_HANDOFF_ROOT': configured}):
                            with self.assertRaisesRegex(ValueError, 'signing handoff mount'):
                                delivery.retire_producer_output(plan)
                            self.assertEqual((slot / 'unsigned.aab').read_bytes(), b'unmodified')
                            self.assertTrue(marker.exists() and reservation.exists())
                    mount.return_value = ['sign-share', '/']
                    # A different share with the same configured tag has no volume marker.
                    original_share = spool.rename(root / 'original-signing-share')
                    spool.mkdir()
                    with self.assertRaisesRegex(ValueError, 'signing handoff mount'):
                        delivery.retire_producer_output(plan)
                    self.assertTrue(marker.exists() and reservation.exists())
                    # Restore both durable volumes with fresh directory identities.
                    spool.rmdir()
                    shutil.copytree(original_share, spool)
                    previous_out = output.parent.rename(root / 'original-output-volume')
                    shutil.copytree(previous_out, output.parent)
                    self.assertFalse(os.path.samefile(spool, original_share))
                    self.assertFalse(os.path.samefile(output.parent, previous_out))
                    # Resume on the original share after cleanup of its slot has completed.
                    with delivery.signer_inputs.open_directory(slot.parent) as handoff_fd:
                        delivery.remove_recorded_output(slot, 41, SHA, parent_fd=handoff_fd)
                    with mock.patch.object(shutil, 'rmtree', side_effect=OSError('interrupted cleanup')):
                        (output / 'apks').mkdir()
                        with self.assertRaisesRegex(OSError, 'interrupted cleanup'):
                            delivery.retire_producer_output(plan)
                    with self.assertRaisesRegex(ValueError, 'delivery run 41'):
                        delivery.site_locks.require_unreserved_checkout(root)
                    delivery.retire_producer_output(plan)
                    # The reservation is gone. A retry must leave a different
                    # writable share alone, even if it has a slot with this ID.
                    mount.return_value = ['another-share', '/']
                    slot.mkdir()
                    (slot / '.aegis-producer').write_text(f'41\n{SHA}\n')
                    with self.assertRaisesRegex(ValueError, 'Reconcile the original signing handoff'):
                        delivery.retire_producer_output(plan)
                    self.assertTrue((slot / '.aegis-producer').is_file())
                    self.assertEqual(list(spool.glob('.aegis-handoff-binding-*')), [])
                    self.assertEqual(list(output.parent.glob('.aegis-output-binding-*')), [])
                delivery.site_locks.require_unreserved_checkout(root)
                self.assertFalse(output.exists())
                self.assertTrue(other.exists())

    def test_candidate_draft_revalidates_tag_and_release_between_assets(self):
        for change in ('retargeted', 'public'):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                directory, digest, origin = sealed_package(root)
                tag = f'candidate/android/{VERSION}-release.{BUILD}'
                plan = {'operation': 'draft', 'destination': 'github-draft', 'tag': tag,
                        'version': VERSION, 'build': BUILD, 'profile': 'release'}
                remote = {'id': 9, 'tag_name': tag, 'draft': True, 'prerelease': True, 'assets': []}
                tag_sha = SHA

                def api(path):
                    if path.startswith('commits/refs%2Ftags%2Fcandidate%2Fandroid%2F'):
                        return {'sha': tag_sha}
                    self.assertEqual(path, 'releases/9')
                    return remote

                def upload(release_id, row):
                    nonlocal tag_sha
                    self.assertEqual(release_id, 9)
                    remote['assets'].append({'name': row['name'], 'state': 'uploaded', 'digest': 'sha256:' + row['sha256']})
                    if change == 'retargeted':
                        tag_sha = '3' * 40
                    else:
                        remote['draft'] = False

                store = self._store()
                pending = {'origin': origin, 'profile': 'release', 'version': VERSION, 'build': BUILD, 'manifestSha256': digest}
                artifact = {'id': 70, 'digest': 'sha256:' + '11' * 32, 'name': 'android-package-41-1'}
                env = {'GITHUB_RUN_ID': '41', 'GITHUB_RUN_ATTEMPT': '1', 'GITHUB_SHA': SHA}
                with (mock.patch.dict('os.environ', env), mock.patch.object(delivery, 'ROOT', root),
                      mock.patch.object(delivery, 'git_output', return_value=SHA),
                      mock.patch.object(delivery.release, '_assert_current_release_source'),
                      mock.patch.object(delivery.release, '_store', return_value=store),
                      mock.patch.object(delivery.release, '_release_by_tag', return_value=remote),
                      mock.patch.object(delivery.release, '_api', side_effect=api),
                      mock.patch.object(delivery.release, '_upload_asset_once', side_effect=upload) as write):
                    delivery.record_package(pending, artifact, 11, store)
                    with self.assertRaisesRegex(ValueError, 'no longer'):
                        delivery.stage_draft(plan, directory)
                    write.assert_called_once()
                    self.assertFalse((root / '.artifacts/release/android' / BUILD / 'github-draft.json').exists())

    def test_bundle_manifest_checks_package_version_and_debuggable(self):
        with tempfile.TemporaryDirectory() as temp:
            chromium = Path(temp)
            jar = chromium / 'src/third_party/android_build_tools/bundletool/cipd/bundletool.jar'
            jar.parent.mkdir(parents=True)
            jar.touch()
            aab = chromium / 'app.aab'

            def manifest(package=archive.APPLICATION_ID, code=BUILD, debug='false', name='Ver 7.2 (339)'):
                return (f'<manifest xmlns:android="http://schemas.android.com/apk/res/android" '
                        f'package="{package}" android:versionCode="{code}" android:versionName="{name}">'
                        f'<application android:debuggable="{debug}"/></manifest>').encode()

            with mock.patch.object(delivery.subprocess, 'run', return_value=mock.Mock(stdout=manifest())) as run:
                delivery.verify_manifest_with_jar(jar, aab, BUILD, None)
                self.assertEqual(run.call_args.args[0][-2:], ['--bundle=' + str(aab), '--module=base'])
                for candidate, error in ((manifest(debug='true'), 'debuggable'),
                                         (manifest(code='2007000340'), 'versionCode'),
                                         (manifest(package='app.gcsa.fixture'), 'versionCode')):
                    run.return_value.stdout = candidate
                    with self.assertRaisesRegex(ValueError, error):
                        delivery.verify_manifest_with_jar(jar, aab, BUILD, None)
                run.return_value.stdout = manifest(code='1', name='0.8.0')
                delivery.verify_manifest_with_jar(jar, aab, '1', '0.8.0')
                with self.assertRaisesRegex(ValueError, 'versionName'):
                    delivery.verify_manifest_with_jar(jar, aab, '1', '0.8.1')

    def _store(self):
        parent = ArchiveAndRecordMatrix()
        api = parent.test_unsafe_members_and_record_replay.__func__ if False else None
        del api, parent

        class Memory:
            def __init__(self):
                self.refs, self.commits = {}, {}

            def request(self, path, payload=None, missing=False):
                if path == '':
                    return {'id': 1348409663}
                if path == records.LEGACY_REFS:
                    return []
                if path == 'git/commits' and payload is not None:
                    digest = __import__('hashlib').sha1(payload['message'].encode()).hexdigest()
                    self.commits[digest] = payload
                    return {'sha': digest}
                if path == 'git/refs' and payload is not None:
                    key = payload['ref'].removeprefix('refs/')
                    self.refs[key] = {'ref': payload['ref'], 'object': {'type': 'commit', 'sha': payload['sha']}}
                    return self.refs[key]
                if path.startswith('git/ref/') and payload is None:
                    found = self.refs.get(path.removeprefix('git/ref/'))
                    return None if found is None and missing else found
                if path.startswith('git/commits/'):
                    digest = path.rsplit('/', 1)[1]
                    body = self.commits[digest]
                    return {'sha': digest, 'parents': [], 'tree': {'sha': body['tree']}, 'message': body['message']}
                raise AssertionError(path)

        return records.Records(Memory(), 1348409663, archive.APPLICATION_ID)

    def test_status_document_and_draft_proof(self):
        remote = {'packageName': play.APPLICATION_ID, 'versionCode': 2007000339, 'processingState': 'NOT_FOUND',
                  'uploadState': 'NOT_FOUND', 'expired': False}
        document = status.status_document({'version': VERSION, 'build': BUILD}, remote,
                                          {'sha': SHA, 'tree': TREE}, 'status', '2026-11-19T00:00:00+00:00')
        self.assertEqual(document['queryMode'], 'status')
        self.assertFalse(document['packageProvenanceVerified'])
        with self.assertRaises(ValueError):
            status.status_document({'version': VERSION, 'build': BUILD}, remote, {'sha': SHA, 'tree': TREE},
                                   'rollout', '2026-11-19T00:00:00+00:00')
        name = archive.asset_names(VERSION, BUILD)[0]
        digest = 'ab' * 32
        proof = {'draft': True, 'tag': f'candidate/android/{VERSION}-release.{BUILD}', 'releaseId': 9, 'sha': SHA,
                 'assets': {name: digest}}
        asset = {'id': 10, 'name': name, 'size': 4, 'state': 'uploaded', 'digest': f'sha256:{digest}'}
        remote = {'id': 9, 'tag_name': proof['tag'], 'draft': True, 'prerelease': True, 'assets': [asset]}
        read = mock.Mock(return_value=(4, digest))
        self.assertTrue(drafts.verify(proof, remote, read)['draft'])
        read.assert_called_once_with(asset)
        for bad in ({**remote, 'draft': False}, {**remote, 'assets': []},
                    {**remote, 'assets': [asset, asset]},
                    {**remote, 'assets': [{**asset, 'digest': 'sha256:' + 'cd' * 32}]}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                drafts.verify(proof, bad, read)
        with self.assertRaisesRegex(ValueError, 'Downloaded'):
            drafts.verify(proof, remote, lambda asset: (4, 'cd' * 32))


def evidence():
    version, build = VERSION, BUILD
    aab, symbols_name = archive.asset_names(version, build)
    manifest = {'repository': release.REPOSITORY, 'platform': 'android', 'applicationId': release.APPLICATION_ID,
                'profile': 'release', 'version': version, 'build': build,
                'source': {'sha': SHA, 'tree': TREE, 'dirty': False},
                'details': {'certificateSha256': 'cd' * 32},
                'assets': [{'name': aab, 'size': 4, 'sha256': 'ab' * 32},
                           {'name': symbols_name, 'size': 4, 'sha256': 'ef' * 32}]}
    origin = {'repository': release.REPOSITORY, 'runId': 41, 'attempt': 1, 'sourceSha': SHA, 'sourceTree': TREE,
              'runIdLocal': 'android-gh-41-1', 'manifestSha256': 'cd' * 32}
    intent = play.draft_intent(version, build, 'release', 'cd' * 32, 'internal')

    def job(job_id, name, run_id):
        return {'id': job_id, 'name': name, 'run_id': run_id, 'run_attempt': 1, 'head_sha': SHA,
                'status': 'completed', 'conclusion': 'success'}

    def workflow(run_id, path, jobs):
        return {'id': run_id, 'run_attempt': 1, 'head_sha': SHA, 'head_branch': 'main', 'status': 'completed',
                'conclusion': 'success', 'event': 'workflow_dispatch', 'path': path,
                'repository': {'id': release.REPOSITORY_ID, 'full_name': release.REPOSITORY},
                'head_repository': {'id': release.REPOSITORY_ID, 'full_name': release.REPOSITORY}, 'jobs': jobs}

    return {'version': version, 'build': build,
            'repository': {'id': release.REPOSITORY_ID, 'full_name': release.REPOSITORY, 'default_branch': 'main'},
            'current_sha': SHA, 'current_tree': TREE,
            'package_run': workflow(41, '.github/workflows/android-delivery-full.yml', [job(11, 'delivery / package', 41)]),
            'upload_run': workflow(43, '.github/workflows/android-delivery-full.yml', [job(12, 'delivery / store', 43)]),
            'package_record': {'origin': origin, 'profile': 'release', 'version': version, 'build': build,
                               'package_job_id': 11, 'artifact_id': 70, 'artifact_name': 'android-package-41-1',
                               'artifact_digest': 'sha256:' + '11' * 32},
            'package_artifact': {'id': 70, 'name': 'android-package-41-1', 'expired': False, 'digest': 'sha256:' + '11' * 32},
            'manifest': manifest, 'manifest_sha256': 'cd' * 32, 'upload_start': intent,
            'upload_result': {'intent': intent, 'uploadRunId': 43, 'uploadRunAttempt': 1,
                              'result': {'status': 'uploaded_draft', 'packageName': release.APPLICATION_ID,
                                         'track': 'internal', 'releaseStatus': 'draft', 'versionCode': int(build)}},
            'status_run': workflow(42, '.github/workflows/android-delivery-full.yml', [job(21, 'delivery / query', 42)]),
            'status_artifact': {'id': 80, 'name': 'android-release-status-42-1', 'expired': False,
                                'digest': 'sha256:' + '22' * 32, 'run_id': 42},
            'status': {'platform': 'android', 'applicationId': release.APPLICATION_ID, 'version': version, 'build': build,
                       'queryMode': 'release-wait', 'readOnly': True, 'packageProvenanceVerified': False,
                       'querySource': {'sha': SHA, 'tree': TREE, 'dirty': False},
                       'remote': {'packageName': release.APPLICATION_ID, 'versionCode': int(build),
                                  'processingState': 'VALID', 'expired': False, 'uploadState': 'COMPLETE',
                                  'buildIdentitySha256': '33' * 32,
                                  'observedAt': datetime.now(timezone.utc).isoformat()}}}


class EvidenceMatrix(unittest.TestCase):
    def test_release_evidence_matrix(self):
        candidate = release.validate_delivery_evidence(evidence(), 'stable', 'prerelease')
        promoted = release.validate_delivery_evidence(evidence(), 'stable', 'stable')
        self.assertEqual(release.build_release_plan(candidate)['releaseIdentitySha256'],
                         release.build_release_plan(promoted, stable_release_id=500)['releaseIdentitySha256'])
        moved = evidence()
        moved['current_sha'] = '9' * 40
        with self.assertRaisesRegex(ValueError, 'current main'):
            release.validate_delivery_evidence(moved, 'stable', 'prerelease')
        self.assertEqual((candidate['packageRunId'], candidate['uploadRunId']), (41, 43))
        recovered = evidence()
        recovered['package_run']['conclusion'] = 'failure'
        self.assertEqual(release.validate_delivery_evidence(recovered, 'stable', 'prerelease')['packageRunId'], 41)
        mutations = [
            ('attempt', lambda value: value['package_run'].__setitem__('run_attempt', 2), 'identity'),
            ('skipped store', lambda value: value['upload_run']['jobs'][0].__setitem__('conclusion', 'skipped'), 'store'),
            ('wrong upload run', lambda value: value['upload_result'].__setitem__('uploadRunId', 44), 'upload run'),
            ('wrong version result', lambda value: value['upload_result']['result'].__setitem__('versionCode', 339), 'upload'),
            ('processing', lambda value: value['status']['remote'].__setitem__('processingState', 'PROCESSING'), 'VALID'),
            ('expired status', lambda value: value['status_artifact'].__setitem__('expired', True), 'artifact'),
            ('alpha profile', lambda value: value['package_record'].__setitem__('profile', 'alpha'), 'producer'),
            ('missing symbols', lambda value: value['manifest']['assets'].pop(), 'symbols|assets|manifest'),
            ('wrong track result', lambda value: value['upload_result']['result'].__setitem__('track', 'production'), 'upload'),
        ]
        for name, mutate, message in mutations:
            value = evidence()
            mutate(value)
            with self.subTest(name=name):
                with self.assertRaisesRegex(ValueError, message):
                    release.validate_delivery_evidence(value, 'stable', 'prerelease')

    def test_observation_window_and_archive_digests(self):
        now = datetime.now(timezone.utc)
        for observed in (now - timedelta(seconds=119), now - timedelta(seconds=1790), now + timedelta(seconds=119)):
            value = evidence()
            value['status']['remote']['observedAt'] = observed.isoformat()
            release.validate_delivery_evidence(value, 'stable', 'prerelease')
        for observed in (now + timedelta(seconds=121), now - timedelta(minutes=31)):
            value = evidence()
            value['status']['remote']['observedAt'] = observed.isoformat()
            with self.subTest(observed=observed.isoformat()):
                with self.assertRaisesRegex(ValueError, 'stale'):
                    release.validate_delivery_evidence(value, 'stable', 'prerelease')
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            raw = io.BytesIO()
            with zipfile.ZipFile(raw, 'w') as zipped:
                zipped.writestr('package.zip', b'sealed')
                zipped.writestr('extra.json', b'{}')
            bundle = root / 'outer.zip'
            bundle.write_bytes(raw.getvalue())
            with self.assertRaises(ValueError):
                release.extract_verified_package_archive(bundle, root / 'package.zip', __import__('hashlib').sha256(bundle.read_bytes()).hexdigest())


class Publisher:
    def __init__(self, plan):
        self.plan = plan
        self.tag = None
        self.release = None
        self.mutations = []
        desired = json.loads((Path(__file__).resolve().parents[2] / release.TAG_RULESET).read_text())
        self.ruleset = {key: value for key, value in desired.items() if key != 'bypass_actors'}
        self.ruleset['id'] = 7
        self.ruleset['name'] = desired['name']
        self.environment = {'id': 901, 'can_admins_bypass': False,
                            'deployment_branch_policy': {'protected_branches': True},
                            'protection_rules': [{'type': 'required_reviewers', 'reviewers': [
                                {'type': 'User', 'reviewer': {'id': 2, 'login': 'Controller'}}]}]}
        self.approval = {'state': 'approved', 'comment': 'publish ' + plan['planSha256'],
                         'environments': [{'id': 901, 'name': release.PRODUCTION_ENVIRONMENT}],
                         'user': {'id': 2, 'login': 'Controller'}}

    def api(self, path, payload=None, method=None):
        if path.startswith('rulesets?') and payload is None:
            return [{'id': 7, 'name': self.ruleset['name']}]
        if path == 'rulesets/7':
            return self.ruleset
        if path.startswith('releases/tags/'):
            if self.release is None or self.release.get('draft') is True:
                raise release.NotFoundError(path)
            return self.release
        if path.startswith('releases?'):
            return [self.release] if self.release and self.release.get('draft') is True else []
        if path == 'releases' and payload is not None:
            self.mutations.append((path, payload))
            self.release = {'id': 500, 'assets': [], **payload}
            return self.release
        if path == 'releases/500' and method == 'PATCH':
            self.mutations.append((path, payload))
            self.release.update(payload)
            return self.release
        if path == 'releases/500':
            return self.release
        if path == 'releases/latest':
            return {'id': 700, 'tag_name': 'v7.2.0.339'}
        if path.startswith('git/ref/tags/'):
            if self.tag is None:
                raise release.NotFoundError(path)
            return {'object': {'type': 'tag', 'sha': self.tag['tag_sha']}}
        if path.startswith('git/tags/'):
            return {'message': self.tag['message'], 'object': {'sha': self.tag['target_sha'], 'type': 'commit'}}
        if path.startswith('environments/'):
            return self.environment
        if path.startswith('collaborators?'):
            return [{'id': 2, 'login': 'Controller', 'permissions': {'admin': True}}]
        if path == 'actions/runs/444/approvals':
            return [self.approval]
        raise AssertionError(path)

    def github(self, path, payload=None, missing=False):
        if path == 'git/tags':
            self.mutations.append((path, payload))
            self.tag = {'tag_sha': 'd' * 40, 'target_sha': payload['object'], 'message': payload['message']}
            return {'sha': 'd' * 40}
        if path == 'git/refs':
            self.mutations.append((path, payload))
            return {'ref': payload['ref'], 'object': {'sha': payload['sha']}}
        raise AssertionError(path)


class PublicationMatrix(unittest.TestCase):
    def setUp(self):
        self.original_api = release._api
        self.original_github = release.records.GitHub
        self.original_source = release._assert_current_release_source

    def tearDown(self):
        release._api = self.original_api
        release.records.GitHub = self.original_github
        release._assert_current_release_source = self.original_source

    def plans(self):
        candidate = release.validate_delivery_evidence(evidence(), 'stable', 'prerelease')
        stable = release.validate_delivery_evidence(evidence(), 'stable', 'stable')
        return release.build_release_plan(candidate), release.build_release_plan(stable, stable_release_id=500)

    def bind(self, state):
        release._api = state.api
        release._assert_current_release_source = lambda plan: None

        class GitHub:
            def __init__(self, repository):
                if repository != release.REPOSITORY:
                    raise AssertionError(repository)

            def request(self, path, payload=None, missing=False):
                return state.github(path, payload, missing)

        release.records.GitHub = GitHub

    def test_prerelease_then_promote_and_reject_early_stable(self):
        prerelease, stable = self.plans()
        self.assertEqual(prerelease['tag'], stable['tag'])
        self.assertNotEqual(prerelease['planSha256'], stable['planSha256'])
        self.assertTrue(prerelease['prerelease'])
        self.assertFalse(prerelease['makeLatest'])
        self.assertFalse(stable['makeLatest'])
        state = Publisher(stable)
        self.bind(state)
        assets = [{'name': name, 'size': 4, 'sha256': digest, 'path': '/tmp/' + name} for name, digest in prerelease['assets'].items()]

        def upload(release_id, asset):
            self.assertEqual(release_id, 500)
            self.assertTrue(state.release['draft'])
            state.release['assets'].append({'name': asset['name'], 'state': 'uploaded', 'digest': 'sha256:' + asset['sha256']})

        with mock.patch.object(release, '_upload_asset_once', side_effect=upload):
            with mock.patch.dict('os.environ', {'EXPECTED_PLAN_SHA256': stable['planSha256'], 'GITHUB_RUN_ID': '444',
                                                'AEGIS_ANDROID_GITHUB_RELEASE_ADMIN_IDS': '2'}):
                with self.assertRaisesRegex(ValueError, 'prerelease'):
                    release.publish_release(stable, assets)
            self.assertIsNone(state.release)
            with mock.patch.dict('os.environ', {'EXPECTED_PLAN_SHA256': prerelease['planSha256'], 'GITHUB_RUN_ID': '444'}):
                release.publish_release(prerelease, assets)
                release.publish_release(prerelease, assets)
            self.assertFalse(state.release['draft'])
            self.assertTrue(state.release['prerelease'])
            self.assertEqual({item['name'] for item in state.release['assets']}, set(prerelease['assets']))
            with mock.patch.dict('os.environ', {'EXPECTED_PLAN_SHA256': stable['planSha256'], 'GITHUB_RUN_ID': '444',
                                                'AEGIS_ANDROID_GITHUB_RELEASE_ADMIN_IDS': '2'}):
                preview = release.preview_release(stable)
                self.assertTrue(preview['existingRelease'])
                release.publish_release(stable, assets)
                release.publish_release(stable, assets)
        self.assertFalse(state.release['prerelease'])
        self.assertEqual(state.release['name'], stable['name'])
        self.assertEqual(sum(path == 'git/tags' for path, _payload in state.mutations), 1)
        promotions = [payload for path, payload in state.mutations
                      if path == 'releases/500' and payload.get('prerelease') is False]
        self.assertEqual(promotions, [{'name': stable['name'], 'body': stable['body'], 'draft': False,
                                       'prerelease': False, 'make_latest': 'false'}])

    def test_same_tag_and_assets_replacement_requires_new_stable_approval(self):
        prerelease, stable = self.plans()
        state = Publisher(stable)
        self.bind(state)
        state.tag = {'tag_sha': 'd' * 40, 'target_sha': SHA, 'message': release._expected_tag_message(prerelease)}
        assets = [{'name': name, 'size': 4, 'sha256': digest} for name, digest in stable['assets'].items()]
        state.release = {'id': 500, 'tag_name': prerelease['tag'], 'draft': False, 'prerelease': True,
                         'name': prerelease['name'], 'body': prerelease['body'],
                         'assets': [{'name': asset['name'], 'state': 'uploaded', 'digest': 'sha256:' + asset['sha256']}
                                    for asset in assets]}
        candidate = release.validate_delivery_evidence(evidence(), 'stable', 'stable')
        with (tempfile.TemporaryDirectory() as temp,
              mock.patch.dict('os.environ', {'GITHUB_OUTPUT': '', 'GITHUB_STEP_SUMMARY': str(Path(temp) / 'summary'),
                                             'GITHUB_RUN_ID': '444', 'AEGIS_ANDROID_GITHUB_RELEASE_ADMIN_IDS': '2'})):
            approved = release._write_plan(candidate, assets, Path(temp) / 'plan.json')
            self.assertEqual(approved['releaseId'], 500)
            self.assertIn('GitHub Release ID: `500`', (Path(temp) / 'summary').read_text())
            self.assertTrue(release.preview_release(approved)['existingRelease'])
            state.approval['comment'] = 'publish ' + approved['planSha256']
            state.release = {**state.release, 'id': 501}
            replacement = release._write_plan(candidate, assets, None)
            self.assertEqual(replacement['releaseId'], 501)
            with self.assertRaisesRegex(ValueError, 'Release ID changed'):
                release.preview_release(approved)
            with mock.patch.dict('os.environ', {'EXPECTED_PLAN_SHA256': approved['planSha256']}):
                with self.assertRaisesRegex(ValueError, 'Post-approval evidence differs'):
                    release.publish_release(replacement, assets)
                with self.assertRaisesRegex(ValueError, 'Release ID differs'):
                    release.publish_release(approved, assets)
        self.assertTrue(state.release['prerelease'])
        self.assertEqual(state.mutations, [])

    def test_stale_observation_does_not_create_a_release(self):
        prerelease, _stable = self.plans()
        prerelease['playObservedAt'] = '2020-01-01T00:00:00+00:00'
        state = Publisher(prerelease)
        state.tag = {'tag_sha': 'd' * 40, 'target_sha': SHA, 'message': release._expected_tag_message(prerelease)}
        self.bind(state)
        with mock.patch.dict('os.environ', {'EXPECTED_PLAN_SHA256': prerelease['planSha256']}):
            with self.assertRaisesRegex(ValueError, 'stale'):
                release.publish_release(prerelease, [])
        self.assertNotIn('releases', [path for path, _payload in state.mutations])

    def test_prerelease_revalidates_draft_and_tag_before_each_asset_write(self):
        for change, error in (('published', 'draft moved'), ('retargeted', 'tag conflicts')):
            with self.subTest(change=change):
                prerelease, _stable = self.plans()
                state = Publisher(prerelease)
                self.bind(state)
                assets = [{'name': name, 'sha256': digest} for name, digest in prerelease['assets'].items()]

                def upload(release_id, asset):
                    self.assertEqual(release_id, 500)
                    state.release['assets'].append({'name': asset['name'], 'state': 'uploaded',
                                                    'digest': 'sha256:' + asset['sha256']})
                    if change == 'published':
                        state.release['draft'] = False
                    else:
                        state.tag['target_sha'] = '3' * 40

                with (mock.patch.object(release, '_upload_asset_once', side_effect=upload) as write,
                      mock.patch.dict('os.environ', {'EXPECTED_PLAN_SHA256': prerelease['planSha256']})):
                    with self.assertRaisesRegex(ValueError, error):
                        release.publish_release(prerelease, assets)
                write.assert_called_once()
                self.assertNotIn('releases/500', [path for path, _payload in state.mutations])

    def test_approval_and_ruleset_matrix(self):
        _prerelease, stable = self.plans()
        state = Publisher(stable)
        self.bind(state)
        with mock.patch.dict('os.environ', {'AEGIS_ANDROID_GITHUB_RELEASE_ADMIN_IDS': '2', 'GITHUB_RUN_ID': '444'}):
            release._check_approval(stable, 444)
            state.approval['comment'] = 'approved'
            with self.assertRaisesRegex(ValueError, 'exact plan digest'):
                release._check_approval(stable, 444)
            state.approval['comment'] = 'publish ' + stable['planSha256']
            state.environment['can_admins_bypass'] = True
            with self.assertRaisesRegex(ValueError, 'admin bypass'):
                release._production_environment_config()
            state.environment['can_admins_bypass'] = False
            state.environment['protection_rules'][0]['reviewers'].append({'type': 'Team', 'reviewer': {'id': 9}})
            with self.assertRaisesRegex(ValueError, 'User reviewers'):
                release._production_environment_config()
        state.ruleset['rules'] = [{'type': 'creation'}, {'type': 'update'}, {'type': 'deletion'}]
        with self.assertRaisesRegex(ValueError, 'creation|update/deletion'):
            release._verify_tag_ruleset()
        state.ruleset.pop('rules')
        with self.assertRaises(ValueError):
            release._verify_tag_ruleset()


if __name__ == '__main__':
    unittest.main()
