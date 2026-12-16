"""Offline admission, allocation and recovery fixtures for candidate delivery."""
from datetime import datetime, timedelta, timezone
import hashlib
import io
import os
from types import SimpleNamespace
import zipfile
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from product_delivery import Records, allocation
from test_product_delivery import FakeGitHub


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(filename))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


plan = load('ios_delivery_plan_tag', 'ios-delivery-plan.py')
tag = plan.tag_delivery
SHA = 'a' * 40
TREE = 'b' * 40
SOURCE = {'sha': SHA, 'tree': TREE}
LINES = [
    {'name': 'main', 'ref': 'refs/heads/main'},
    {'name': 'releases/ios/1.0', 'ref': 'refs/heads/releases/ios/1.0'},
    {'name': 'releases/ios/1.1', 'ref': 'refs/heads/releases/ios/1.1'},
]
ENV = {
    'AEGIS_IOS_TAG_DELIVERY_CHANNELS': 'alpha,beta,release',
    'AEGIS_IOS_TAG_ALPHA_GROUPS': 'Alpha Internal',
    'AEGIS_IOS_TAG_BETA_GROUPS': 'Beta Internal',
    'AEGIS_IOS_TAG_RELEASE_GROUPS': 'Release Internal',
}


def ref(channel, build='201', version='1.2.0'):
    return f'refs/tags/candidate/ios/v{version}.{build}-{channel}'


class TagSyntaxTests(unittest.TestCase):
    def setUp(self):
        checkout = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (checkout / 'apps/ios').mkdir(parents=True)
        (checkout / 'apps/ios/project.yml').write_text(
            'settings:\n  base:\n    MARKETING_VERSION: "1.1.0"\n    CURRENT_PROJECT_VERSION: 48\n')
        self.enterContext(patch.object(tag, 'PROJECT_ROOT', checkout))

    def test_three_channels_parse_version_and_build(self):
        for channel in ('alpha', 'beta', 'release'):
            parsed = tag.parse_candidate(ref(channel))
            self.assertEqual((parsed['channel'], parsed['version'], parsed['build']), (channel, '1.2.0', '201'))

    def test_malformed_tags_are_rejected_without_a_draft_fallback(self):
        for value in (
            'refs/tags/candidate/ios/v01.2.0.201-alpha',
            'refs/tags/candidate/ios/v1.2.201-alpha',
            'refs/tags/candidate/ios/v1.2.0.1.201-alpha',
            'refs/tags/candidate/ios/v1.2.0.201',
            'refs/tags/candidate/ios/v1.2.0.201-Alpha',
            'refs/tags/candidate/ios/v1.2.0.0201-alpha',
        ):
            with self.subTest(value=value), self.assertRaises(ValueError):
                tag.parse_candidate(value)

    def test_old_syntax_stays_on_the_private_draft_path(self):
        normalized = plan.normalize('push', 'refs/tags/candidate/ios/1.2.0-alpha.39', {}, tag_env=ENV)
        self.assertEqual(
            (normalized['operation'], normalized['destination'], normalized['tag_delivery'], normalized['recoverable']),
            ('package', 'github-draft', 'false', ''),
        )

    def test_disabled_channel_and_marketing_mismatch_reject_before_occupation(self):
        with self.assertRaisesRegex(ValueError, 'not enabled'):
            tag.admit_push(tag.parse_candidate(ref('beta')), {'AEGIS_IOS_TAG_DELIVERY_CHANNELS': 'alpha'})
        with self.assertRaisesRegex(ValueError, 'project.yml'):
            tag.admit_push(tag.parse_candidate(ref('alpha', build='48', version='1.2.0')), ENV)
        with self.assertRaisesRegex(ValueError, 'project.yml'):
            tag.admit_push(tag.parse_candidate(ref('alpha', build='49', version='1.1.0')), ENV)

    def test_enabled_tag_becomes_a_testflight_upload(self):
        normalized = plan.normalize('push', ref('alpha', build='48', version='1.1.0'), {}, tag_env=ENV)
        self.assertEqual(
            (normalized['operation'], normalized['profile'], normalized['version'], normalized['build'],
             normalized['destination'], normalized['tag_delivery'], normalized['tag_groups'], normalized['recoverable']),
            ('package-upload', 'alpha', '1.1.0', '48', 'testflight', 'true', 'Alpha Internal', ''),
        )
        with self.assertRaises(ValueError):
            plan.normalize('push', ref('alpha'), {'product': 'Release'}, tag_env=ENV)

    def test_manual_annotation_pins_tag_object_and_enrolls_only_main(self):
        env = dict(ENV, GITHUB_SHA=SHA, GITHUB_REPOSITORY='gcsagroup/aegis-browser',
                   SHARED_IOS_LABEL='shared', SHARED_IOS_RUNNER_NAME='SigningMac')
        candidate = ref('beta', build='48', version='1.1.0')
        annotation = dict(object=dict(type='commit', sha=SHA),
                          message='aegis-ios-signing-v1\n'+json.dumps(dict(signingMode='manual', sourceSha=SHA)))
        api = {'git/ref/heads/main': dict(object=dict(sha=SHA)), 'git/tags/'+TREE: annotation,
               'git/ref/'+candidate.removeprefix('refs/'): dict(object=dict(type='tag', sha=TREE))}
        values = plan.normalize('push', candidate, {}, tag_env=env)
        plan.bind_push_signing(values, env, api.__getitem__)
        plan.signing_runner(values, env)
        self.assertEqual((values['tag_object'], values['signing_mode'], values['recoverable'],
                          values['recovery_kind'], values['signing_runner_name']),
                         (TREE, 'manual', 'true', 'standard', 'SigningMac'))
        api['git/ref/heads/main']['object']['sha'] = TREE
        values = plan.normalize('push', candidate, {}, tag_env=env)
        plan.bind_push_signing(values, env, api.__getitem__)
        self.assertNotEqual(values['recoverable'], 'true')
        annotation['message'] = annotation['message'].replace(SHA, TREE)
        with self.assertRaises(ValueError):
            plan.bind_push_signing(values, env, api.__getitem__)

    def test_push_rerun_is_rejected(self):
        with self.assertRaisesRegex(ValueError, 'cannot be rerun'):
            tag.require_first_attempt('package-upload', '2')
        tag.require_first_attempt('package-upload', '1')


class OccupationTests(unittest.TestCase):
    def setUp(self):
        self.store = Records(FakeGitHub(), 123, '456')

    def refs(self):
        return [row['ref'] for row in self.store.api.refs.values()]

    def claim(self, build='201', version='1.2.0', channel='alpha', line='main', asc=200, public=(), lines=None, refs=None):
        return tag.claim_build(
            self.store, application='456', version=version, build=build, channel=channel,
            tag=f'candidate/ios/v{version}.{build}-{channel}', source=SOURCE, run_id='9001', attempt='1',
            asc_max=asc, public_refs=list(public) + (self.refs() if refs is None else refs), groups='Alpha Internal',
            line_name=line, lines=LINES if lines is None else lines,
        )

    def test_build_must_exceed_high_water_history_and_asc(self):
        self.claim()
        with self.assertRaisesRegex(ValueError, 'high-water'):
            self.claim(build='201', asc=0)
        with self.assertRaisesRegex(ValueError, 'high-water'):
            self.claim(build='202', asc=202)
        with self.assertRaisesRegex(ValueError, 'high-water'):
            self.claim(build='202', asc=0, public=[ref('beta', build='202')])

    def test_competing_claims_with_stale_refs_cannot_advance_or_export_twice(self):
        stale = self.refs()
        self.claim(build='201', refs=stale)
        before = set(self.store.api.refs)
        with self.assertRaisesRegex(ValueError, 'already recorded'):
            self.claim(build='202', refs=stale)
        self.assertEqual(set(self.store.api.refs), before)
        self.assertEqual(self.claim(build='202')['highWater']['previous'], '201')

    def test_dispatch_shares_normalized_water_and_manual_tag_leaves_export_to_enrolled_mac(self):
        tag.claim_dispatch(self.store, '1.2', '201', self.refs(), 200, '77')
        with self.assertRaisesRegex(ValueError, 'high-water'):
            self.claim()
        claim = tag.claim_build(self.store, application='456', version='1.2.0', build='202', channel='alpha',
                                tag='candidate/ios/v1.2.0.202-alpha', source=SOURCE, run_id='78', attempt='1',
                                asc_max=200, public_refs=self.refs(), groups='Internal', line_name='main',
                                lines=LINES, signing='manual', tag_object=SHA)
        self.assertIsNone(self.store.read('export-start', claim['allocation']))
        self.assertEqual(claim['highWater']['previous'], '201')
        with self.assertRaisesRegex(ValueError, 'high-water'):
            tag.claim_dispatch(self.store, '1.2', '202', self.refs(), 200, '79')
        delivery = plan.recovery.Delivery(self.store, '1.2.0', '202', SOURCE, '78', 'Mac', Path('fixture'))
        run = dict(id=78, run_attempt=1, head_sha=SHA, event='push', head_branch=claim['tag']['tag'],
                   display_title='iOS Delivery package ' + claim['tag']['tag'], status='in_progress',
                   path='.github/workflows/ios-delivery.yml', repository={'id': 123}, head_repository={'id': 123})
        original = self.store.api.request
        with patch.object(self.store.api, 'request', side_effect=lambda path, **kw: run if path == 'actions/runs/78' else original(path, **kw)):
            delivery.workflow('78', plan.recovery.PRIMARY, 'in_progress')
            run['head_branch'] = 'main'
            with self.assertRaises(ValueError):
                delivery.workflow('78', plan.recovery.PRIMARY, 'in_progress')

    def test_rejection_does_not_write_and_reuse_is_rejected(self):
        before = len(self.store.api.refs)
        with self.assertRaises(ValueError):
            self.claim(channel='alpha', line='releases/ios/1.1')
        self.assertEqual(len(self.store.api.refs), before)
        self.claim()
        key = allocation('456', '1.2.0', '203')
        self.store.create('export-start', key, {'source': SOURCE, 'profile': 'alpha', 'run_id': '1', 'attempt': '1'})
        with self.assertRaisesRegex(ValueError, 'already recorded'):
            self.claim(build='203')

    def test_release_cannot_go_backwards(self):
        with self.assertRaisesRegex(ValueError, 'public release'):
            self.claim(channel='release', version='1.2.0', public=['refs/tags/ios/1.3.0-release.20'],
                       lines=[{'name': 'main', 'ref': 'refs/heads/main'}])

    def test_new_version_starts_at_one_and_same_version_keeps_its_counter(self):
        self.claim()
        result = self.claim(build='1', version='1.1.1', channel='beta', line='releases/ios/1.1', asc=0)
        self.assertEqual(result['highWater']['previous'], '0')
        self.assertEqual(self.claim(build='202')['highWater']['previous'], '201')
        with self.assertRaisesRegex(ValueError, 'high-water'):
            self.claim(build='1', version='1.1.1', channel='release', line='releases/ios/1.1', asc=0)

    def test_retirement_preserves_the_claim_and_blocks_recovery(self):
        first = self.claim()
        tag.retire(self.store, '456', '1.2.0', '201', 'C1', '9100')
        self.assertEqual(self.store.read('tag-delivery', first['allocation']), first['tag'])
        with self.assertRaisesRegex(ValueError, 'Retired'):
            tag.attach_cloud_recovery(dict(version='1.2.0', build='201'), self.store, '456')

    def test_second_recovery_cannot_claim_the_same_upload(self):
        key = allocation('456', '1.2.0', '201')
        self.store.create('upload-start', key, {'run': '1'})
        with self.assertRaises(ValueError):
            self.store.create('upload-start', key, {'run': '2'})


class LineTests(unittest.TestCase):
    def test_maintenance_line_accepts_only_its_own_non_alpha_versions(self):
        tag.require_line_version('releases/ios/1.1', '1.1.1', 'release', LINES)
        for version, channel, line in (
            ('1.2.0', 'release', 'releases/ios/1.1'),
            ('1.1.1', 'alpha', 'releases/ios/1.1'),
            ('1.1.0', 'release', 'main'),
            ('1.0.4', 'beta', 'retired'),
        ):
            with self.subTest(version=version, channel=channel, line=line), self.assertRaises(ValueError):
                tag.require_line_version(line, version, channel, LINES)

    def test_removed_line_is_rejected(self):
        admitted = [line for line in LINES if line['name'] != 'releases/ios/1.0']
        with self.assertRaisesRegex(ValueError, 'not admitted'):
            tag.require_line_version('releases/ios/1.0', '1.0.4', 'release', admitted)


class RecoveryTests(unittest.TestCase):
    def test_manual_schema_stays_manual_and_cloud_recovery_does_not_pin_a_runner(self):
        store = Records(FakeGitHub(), 123, '456')
        tag.claim_build(
            store, application='456', version='1.2.0', build='201', channel='alpha',
            tag='candidate/ios/v1.2.0.201-alpha', source=SOURCE, run_id='3701', attempt='1',
            asc_max=0, public_refs=[], groups='Alpha Internal', line_name='main', tag_object=SHA,
            lines=[{'name': 'main', 'ref': 'refs/heads/main'}],
        )
        values = dict.fromkeys(plan.FIELDS, '')
        values.update(version='1.2.0', build='201', original_run_id='3701', recoverable='true')
        self.assertTrue(tag.attach_cloud_recovery(values, store, '456'))
        self.assertEqual(values['recovery_kind'], 'tag-cloud')
        self.assertEqual(values['recoverable'], 'false')
        plan.signing_runner(values, {'SHARED_IOS_LABEL': 'shared-signing', 'SHARED_IOS_RUNNER_NAME': 'original'})
        self.assertEqual(json.loads(values['signing_runner_labels']), ['self-hosted', 'macOS', 'ARM64', 'shared-signing'])
        self.assertIsNone(values.get('signing_runner_name'))
        manual = Records(FakeGitHub(), 123, '456')
        manual.create('export-start', allocation('456', '1.2.0', '201'), {
            'schema': plan.recovery.SCHEMA, 'version': '1.2.0', 'build': '201', 'run_id': '3701',
            'kind': 'standard', 'profile': 'alpha', 'runner': 'original runner',
        })
        resolved = dict.fromkeys(plan.FIELDS, '')
        resolved.update(version='1.2.0', build='201', original_run_id='3701')
        plan.resolve_recovery(resolved, manual)
        self.assertEqual(resolved['recovery_kind'], 'standard')
        self.assertNotEqual(resolved['recovery_kind'], 'tag-cloud')


class CloudWorkflowTests(unittest.TestCase):
    def setUp(self):
        from test_ios_durable import ProductAPI, action, durable
        self.action = action
        self.api = ProductAPI()
        self.store = Records(self.api, durable.REPOSITORY_ID, durable.APPLICATION)
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        now = datetime.now(timezone.utc)
        name = 'candidate/ios/v1.2.0.201-alpha'
        self.env = dict(ENV, GITHUB_EVENT_NAME='workflow_dispatch', GITHUB_REF='refs/heads/main',
                        GITHUB_RUN_ID='11', GITHUB_RUN_ATTEMPT='1', GITHUB_SHA=SHA, GITHUB_REPOSITORY=durable.REPOSITORY,
                        PACKAGE_RUN_ID='10', RELEASE_TAG=name, RELEASE_TAG_OBJECT=SHA, RELEASE_VERSION='1.2.0', RELEASE_BUILD='201',
                        RELEASE_PROFILE='alpha', SOURCE_ATTEMPT='1', RELEASE_STAGE='upload', IMPORT_KIND='tag-cloud',
                        RELEASE_RUN_ID='ios-gh-11-1', RELEASE_DESTINATION='testflight')
        self.api.run.update(event='push', head_branch=name, created_at=now.isoformat())
        self.api.refs['heads/main'] = self.api.refs['tags/' + name] = {'object': {'sha': SHA}}
        self.api.artifact.update(expires_at=(now + timedelta(days=29)).isoformat(), workflow_run=dict(id=10))
        self.key = tag.claim_build(self.store, application=durable.APPLICATION, version='1.2.0', build='201',
                                   channel='alpha', tag=name, source=SOURCE, run_id='10', attempt='1', asc_max=200,
                                   public_refs=[], groups='Internal', line_name='main', lines=LINES, tag_object=SHA)['allocation']
        directory = self.root/'original'
        directory.mkdir()
        assets = []
        for member in ['app.ipa', *sorted(action.transport.CLOUD_EVIDENCE)]:
            (directory/member).write_bytes(b'fixture')
            assets.append(dict(name=member, size=7, sha256=action.transport.digest(directory/member)))
        manifest = dict(repository=durable.REPOSITORY, source=dict(SOURCE, dirty=False), platform='ios',
                        applicationId='com.gcsa.aegis', format='ipa', version='1.2.0', build='201', profile='alpha',
                        assets=assets, details=dict(signingMode='cloud'))
        (directory/'ios-manifest.json').write_text(json.dumps(manifest))
        digest = self.env['RELEASE_MANIFEST_SHA256'] = action.transport.digest(directory/'ios-manifest.json')
        (directory/'ios-manifest.json.sha256').write_text(digest + '  ios-manifest.json\n')
        origin = dict(repository=durable.REPOSITORY, runId=10, attempt=1, sourceSha=SHA, sourceTree=TREE,
                      manifestSha256=digest, runIdLocal='ios-gh-10-1')
        (directory/'package-origin.json').write_text(json.dumps(origin))
        inner, outer = io.BytesIO(), io.BytesIO()
        with zipfile.ZipFile(inner, 'w') as payload:
            for path in directory.iterdir():
                payload.writestr(path.name, path.read_bytes())
        with zipfile.ZipFile(outer, 'w') as artifact:
            artifact.writestr('package.zip', inner.getvalue())
        self.payload = outer.getvalue()
        self.api.artifact.update(digest='sha256:' + hashlib.sha256(self.payload).hexdigest())
        with patch.object(durable, 'source', return_value=SOURCE), patch.object(durable, 'records', return_value=self.store):
            durable.seal(directory, dict(GITHUB_EVENT_NAME='push', RELEASE_TAG=name, GITHUB_STEP_SUMMARY=self.root/'summary'))
        original = self.api.request
        def request(path, *args, **kwargs):
            if path == 'actions/artifacts/30':
                return self.api.artifact
            if path.startswith('actions/workflows/'):
                return dict(workflow_runs=[self.api.run])
            return original(path, *args, **kwargs)
        self.enterContext(patch.object(self.api, 'request', side_effect=request))
        self.apple = dict(buildId=None, uploads=[], processingState='NOT_FOUND', observedAt=now.isoformat(),
                          appId=durable.APPLICATION, version='1.2.0', build='201')
        self.intent = dict(operation='apple-upload', applicationId='com.gcsa.aegis', platform='ios', format='ipa',
                           version='1.2.0', build='201', profile='alpha', manifestSha256=digest, parameters={})

    def test_c1_unsealed_claim_is_retired_without_upload(self):
        del self.api.refs[self.store.path('package', self.key)]
        self.assertEqual(tag.recover_cloud(self.store, self.env, self.apple), 'retire')
        self.assertEqual(self.store.read('tag-retired', self.key)['retireReason'], 'C1')
        self.assertIsNone(self.store.read('upload-start', self.key))

    def test_package_command_and_pending_tag_writer(self):
        action = self.action
        env = dict(self.env, GITHUB_EVENT_NAME='push', RELEASE_STAGE='package', RELEASE_SIGNING_MODE='manual')
        with patch.dict(os.environ, env, clear=True), patch.object(action, 'run', side_effect=InterruptedError) as runner:
            with self.assertRaises(InterruptedError):
                action.package()
            args = runner.call_args.args
            self.assertEqual(args[args.index('--tag') + 1], env['RELEASE_TAG'])
            self.assertEqual(args[args.index('--signing-mode') + 1], 'manual')
            self.assertNotIn('--repository', args)
        other = dict(self.api.run, id=42, status='in_progress', head_branch='candidate/ios/v1.2.0.201-beta')
        def api(path):
            return other if path == 'actions/runs/42' else dict(workflow_runs=[other])
        with patch.dict(os.environ, env, clear=True), patch.object(action, 'api', side_effect=api):
            with self.assertRaisesRegex(ValueError, 'Earlier upload'):
                action.check_new_upload_runs()

    def test_preclaim_only_matches_the_original_export(self):
        from test_ios_durable import durable
        args = ['ios-durable.py', 'export-start', '--version', '1.2.0', '--build', '201', '--profile', 'alpha']
        env = dict(self.env, GITHUB_RUN_ID='10', GITHUB_EVENT_NAME='push')
        with (patch.object(durable, 'records', return_value=self.store), patch.object(durable, 'source', return_value=SOURCE),
              patch.dict(os.environ, env, clear=True), patch('sys.argv', args)):
            with self.assertRaises(ValueError):
                durable.main()
            del self.api.refs[self.store.path('package', self.key)]
            durable.main()
            for change in [dict(GITHUB_RUN_ID='12'), dict(GITHUB_EVENT_NAME='workflow_dispatch'), dict(RELEASE_TAG='other')]:
                with patch.dict(os.environ, change), self.assertRaises(ValueError):
                    durable.main()

    def test_push_forwards_the_claimed_tag_and_groups_only(self):
        action = self.action
        env = dict(self.env, GITHUB_EVENT_NAME='push', GITHUB_RUN_ID='10', RELEASE_RUN_ID='ios-gh-10-1',
                   RELEASE_STAGE='distribute', RELEASE_DESTINATION='testflight-internal', RELEASE_LINE='main',
                   RELEASE_TAG_OBJECT=SHA, RELEASE_GROUPS='Internal', IMPORT_KIND='tag-distribute')
        with (patch.dict(os.environ, env, clear=True), patch.object(action.durable, 'records', return_value=self.store),
              patch.object(action, 'run') as runner):
            action.stage()
            args = runner.call_args.args
            self.assertEqual(args[args.index('--tag') + 1], env['RELEASE_TAG'])
            self.assertEqual(args[args.index('--groups') + 1], 'Internal')
            for change in [dict(RELEASE_GROUPS='Other'), dict(GITHUB_RUN_ID='11'), dict(RELEASE_TAG_OBJECT=TREE),
                           dict(RELEASE_DESTINATION='testflight-external'), dict(RELEASE_MANIFEST_SHA256='f'*64)]:
                with patch.dict(os.environ, change), self.assertRaises(ValueError):
                    action.stage()
            runner.assert_called_once()

    def test_c2_import_preserves_original_identity_and_only_accepts_the_sealed_envelope(self):
        self.assertEqual(tag.recover_cloud(self.store, self.env, self.apple), 'upload')
        action = self.action
        def download(args, stdout, **kwargs):
            stdout.write(self.payload)
            return SimpleNamespace(returncode=0)
        with (patch.dict(os.environ, self.env, clear=True), patch.object(action, 'ROOT', self.root),
              patch.object(action, 'source', return_value=(SHA, TREE)), patch.object(action, 'api', side_effect=self.api.request),
              patch.object(action.durable, 'records', return_value=self.store), patch.object(action, 'output') as output,
              patch.object(action, 'run') as runner, patch.object(action.subprocess, 'run', side_effect=download)):
            self.payload += b'x'
            with self.assertRaisesRegex(ValueError, 'artifact bytes'):
                action.import_package()
            self.payload = self.payload[:-1]
            action.import_package()
            output.assert_any_call('run_id', 'ios-gh-10-1')
            self.assertEqual((action.directory()/'app.ipa').read_bytes(), b'fixture')
            with patch.dict(os.environ, RELEASE_RUN_ID='ios-gh-11-1'), self.assertRaises(ValueError):
                action.stage()
            action.stage()
            args = runner.call_args.args
            self.assertEqual(args[args.index('--run-id') + 1], 'ios-gh-10-1')
            self.store.create('upload-start', self.key, self.intent)
            with self.assertRaises(ValueError):
                action.stage()

    def test_c2_rejects_pending_upload_changed_origin_artifact_or_tag(self):
        with self.assertRaises(ValueError):
            tag.recover_cloud(self.store, self.env, dict(self.apple, uploads=[{'state': 'AWAITING_UPLOAD'}]))
        for obj, patch_values in [(self.api.run, dict(event='workflow_dispatch')), (self.api.artifact, dict(expired=True)),
                                  (self.api.artifact, dict(digest='sha256:' + '0'*64)), (self.env, dict(PACKAGE_RUN_ID='99')),
                                  (self.env, dict(GITHUB_REF='refs/heads/other')), (self.api.run, dict(run_attempt=2))]:
            with patch.dict(obj, patch_values), self.assertRaises(ValueError):
                tag.recover_cloud(self.store, self.env, self.apple)
        self.api.refs['tags/' + self.env['RELEASE_TAG']] = {'object': {'sha': TREE}}
        with self.assertRaises(ValueError):
            tag.recover_cloud(self.store, self.env, self.apple)
        self.assertIsNone(self.store.read('upload-start', self.key))

    def test_missing_or_stale_inventory_cannot_authorize_a_transfer_or_reconciliation(self):
        for apple in [{}, dict(self.apple, appId='wrong'), dict(self.apple, observedAt='2000-01-01T00:00:00Z')]:
            with self.assertRaises(ValueError):
                tag.recover_cloud(self.store, self.env, apple)
        self.assertIsNone(self.store.read('upload-start', self.key))

    def test_moved_line_retires_after_fresh_absence_only(self):
        env = dict(self.env, GITHUB_SHA=TREE)
        with self.assertRaises(ValueError):
            tag.recover_cloud(self.store, env, dict(self.apple, uploads=[{'state': 'AWAITING_UPLOAD'}]))
        self.assertIsNone(self.store.read('tag-retired', self.key))
        self.assertEqual(tag.recover_cloud(self.store, env, self.apple), 'retire')
        self.assertEqual(self.store.read('tag-retired', self.key)['retireReason'], 'C2x')

    def test_c3_real_reconciliation_requires_checksum_linkage_and_never_returns_upload(self):
        self.store.create('upload-start', self.key, self.intent)
        with self.assertRaises(ValueError):
            tag.recover_cloud(self.store, self.env, self.apple)
        row = dict(id='upload', buildId='build', state='COMPLETE', ipaSha256='a'*64)
        self.apple.update(buildId='build', processingState='VALID', expired=False, buildAudienceType='INTERNAL_ONLY',
                          internalState='READY_FOR_BETA_TESTING', uploads=[row])
        with self.assertRaises(ValueError):
            tag.recover_cloud(self.store, self.env, self.apple)
        self.assertIsNone(self.store.read('upload-result', self.key))
        row.update(ipaSha256=None, ipaMd5=hashlib.md5(b'fixture', usedforsecurity=False).hexdigest())
        self.assertEqual(tag.recover_cloud(self.store, self.env, self.apple), 'reconcile')
        self.assertEqual(self.store.read('upload-result', self.key)['intent'], self.intent)
        self.assertEqual(tag.recover_cloud(self.store, self.env, self.apple), 'status')


class HistoricalTagTests(unittest.TestCase):
    def test_historical_max_uses_old_new_and_public_build_numbers(self):
        refs = [
            'refs/tags/candidate/ios/1.0.1-release.20',
            'refs/tags/candidate/ios/v1.2.0.201-alpha',
            'refs/tags/ios/1.0.3-release.38',
            'refs/tags/unrelated',
        ]
        trigger = refs[1]
        self.assertEqual(tag.historical_build_max(refs, '1.2.0', trigger), 0)
        self.assertEqual(tag.highest_public_release(refs), (1, 0, 3))
        refs += ['refs/tags/ios/v1.2.0.48-beta', 'refs/tags/candidate/ios/1.2-alpha.47',
                 'refs/tags/ios/v1.3.0.1-release']
        self.assertEqual(tag.historical_build_max(refs, '1.2.0', trigger), 48)
        self.assertEqual(tag.highest_public_release(refs), (1, 3, 0))


if __name__ == '__main__':
    unittest.main()
