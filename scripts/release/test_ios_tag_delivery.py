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


def native_project(test, version, build):
    checkout = Path(test.enterContext(tempfile.TemporaryDirectory()))
    (checkout / 'apps/ios').mkdir(parents=True)
    (checkout / 'apps/ios/project.yml').write_text(
        f'settings:\n  base:\n    MARKETING_VERSION: "{version}"\n    CURRENT_PROJECT_VERSION: {build}\n')
    test.enterContext(patch.object(tag, 'PROJECT_ROOT', checkout))


class TagSyntaxTests(unittest.TestCase):
    def setUp(self):
        native_project(self, '1.1.0', '48')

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

    def test_dispatch_rejects_native_mismatch_without_consuming_the_build(self):
        native_project(self, '12.0.0', '450')
        for version, build in [('12.0.0', '451'), ('12.0.1', '450'), ('12.0', '450')]:
            with self.subTest(version=version, build=build), self.assertRaisesRegex(ValueError, 'project.yml'):
                tag.claim_dispatch(self.store, version, build, self.refs(), 0, '20')
            self.assertFalse(self.store.api.refs)
            self.assertFalse(self.store.api.commits)
        native_project(self, '12.0.0', '451')
        tag.claim_dispatch(self.store, '12.0.0', '451', self.refs(), 450, '21')
        with self.assertRaisesRegex(ValueError, 'high-water'):
            tag.claim_dispatch(self.store, '12.0.0', '451', self.refs(), 450, '22')

    def test_import_keeps_the_producer_identity_when_the_project_has_advanced(self):
        native_project(self, '12.0.0', '451')
        tag.claim_dispatch(self.store, '12.0.0', '450', self.refs(), 450, '20', imported=True)
        train = tag.high_water_key(self.store.application, '12.0.0')
        self.assertEqual(tag.previous_claim(self.store, train, self.refs(), owner=('450', '20')), 450)

    def test_disabled_switch_old_draft_and_import_cannot_skip_shared_order(self):
        native_project(self, '1.2', '206')
        with patch.dict(os.environ, AEGIS_IOS_TAG_DELIVERY_CHANNELS=''):
            self.claim(build='205')
            old = 'refs/tags/candidate/ios/1.2-alpha.204'
            refs = self.refs() + [old]
            for options in [{}, dict(triggering_ref=old), dict(imported=True)]:
                with self.assertRaisesRegex(ValueError, 'high-water'):
                    tag.claim_dispatch(self.store, '1.2', '204', refs, 0, '20', **options)
            old = old.replace('204', '206')
            tag.claim_dispatch(self.store, '1.2', '206', refs + [old], 0, '21', triggering_ref=old)
            tag.claim_dispatch(self.store, '1.2.0', '206', self.refs(), 206, '21', imported=True)
            with self.assertRaisesRegex(ValueError, 'different producer'):
                tag.claim_dispatch(self.store, '1.2', '206', self.refs(), 206, '22', imported=True)
            with self.assertRaisesRegex(ValueError, 'high-water'):
                tag.claim_dispatch(self.store, '1.2', '207', self.refs(), 208, '23')

    def test_dispatch_draft_excludes_only_exact_legacy_tag(self):
        native_project(self, '1.2', '206')
        self.claim(build='205')
        old_tag = 'candidate/ios/1.2-alpha.206'
        old_ref = 'refs/tags/' + old_tag
        env = {
            'GITHUB_EVENT_NAME': 'workflow_dispatch',
            'GITHUB_REF': 'refs/heads/main',
            'RELEASE_OPERATION': 'package',
            'RELEASE_DESTINATION': 'github-draft',
            'RELEASE_VERSION': '1.2',
            'RELEASE_PROFILE': 'alpha',
            'RELEASE_BUILD': '206',
            'RELEASE_TAG': old_tag,
        }
        for bad in (
            {k: v for k, v in env.items() if k != 'RELEASE_TAG'},
            {**env, 'RELEASE_TAG': ''},
            {**env, 'RELEASE_TAG': 'candidate/ios/1.3-alpha.206'},
            {**env, 'RELEASE_TAG': 'candidate/ios/1.2-beta.206'},
            {**env, 'RELEASE_TAG': 'candidate/ios/1.2-alpha.205'},
            {**env, 'RELEASE_TAG': old_ref},
            {**env, 'RELEASE_TAG': 'candidate/ios/v1.2.0.206-alpha'},
            {**env, 'RELEASE_VERSION': '1.2.0', 'RELEASE_TAG': 'candidate/ios/v1.2.0.206-alpha'},
            {**env, 'RELEASE_PROFILE': '', 'RELEASE_TAG': 'candidate/ios/1.2-.206'},
        ):
            with self.subTest(bad=bad.get('RELEASE_TAG')), self.assertRaisesRegex(ValueError, 'exact legacy Draft'):
                tag.dispatch_triggering_ref(bad)
        for other in (
            {**env, 'RELEASE_DESTINATION': 'testflight'},
            {k: v for k, v in env.items() if k != 'RELEASE_DESTINATION'},
            {**env, 'RELEASE_OPERATION': 'package-upload'},
            {**env, 'RELEASE_OPERATION': 'upload'},
        ):
            with self.subTest(other=(other['RELEASE_OPERATION'], other.get('RELEASE_DESTINATION'))):
                self.assertIsNone(tag.dispatch_triggering_ref(other))
        push_env = {'GITHUB_EVENT_NAME': 'push', 'GITHUB_REF': old_ref, 'RELEASE_OPERATION': 'package', 'RELEASE_TAG': old_tag}
        self.assertEqual(tag.dispatch_triggering_ref(push_env), old_ref)
        for invalid in (
            {**push_env, 'GITHUB_REF': 'refs/heads/main'},
            {**push_env, 'RELEASE_OPERATION': 'package-upload'},
            {**env, 'RELEASE_OPERATION': 'recover-delivery'},
        ):
            with self.assertRaisesRegex(ValueError, 'Invalid dispatch allocation'):
                tag.dispatch_triggering_ref(invalid)

        triggering_ref = tag.dispatch_triggering_ref(env)
        self.assertEqual(triggering_ref, old_ref)
        with self.assertRaisesRegex(ValueError, 'exact legacy Draft'):
            tag.claim_dispatch(self.store, '1.2', '206', self.refs(), '0', '21', triggering_ref=triggering_ref)
        for conflict in (ref('alpha', build='206'), 'refs/tags/candidate/ios/1.2-beta.206'):
            with self.subTest(conflict=conflict), self.assertRaisesRegex(ValueError, 'high-water'):
                tag.claim_dispatch(self.store, '1.2', '206', self.refs() + [old_ref, conflict], '0', '21',
                                   triggering_ref=triggering_ref)
        with self.assertRaisesRegex(ValueError, 'high-water'):
            tag.claim_dispatch(self.store, '1.2', '206', self.refs() + [old_ref], '0', '21')
        tag.claim_dispatch(self.store, '1.2', '206', self.refs() + [old_ref], '0', '21', triggering_ref=triggering_ref)
        with self.assertRaisesRegex(ValueError, 'high-water'):
            tag.claim_dispatch(self.store, '1.2', '206', self.refs() + [old_ref], '0', '22', triggering_ref=triggering_ref)

    def test_competing_claims_with_stale_refs_cannot_advance_or_export_twice(self):
        stale = self.refs()
        self.claim(build='201', refs=stale)
        before = set(self.store.api.refs)
        with self.assertRaisesRegex(ValueError, 'already recorded'):
            self.claim(build='202', refs=stale)
        self.assertEqual(set(self.store.api.refs), before)
        self.assertEqual(self.claim(build='202')['highWater']['previous'], '201')

    def test_dispatch_shares_normalized_water_and_manual_tag_leaves_export_to_enrolled_mac(self):
        native_project(self, '1.2', '201')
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
        with self.assertRaisesRegex(ValueError, 'Manual recovery requires main'):
            plan.resolve_recovery(dict(resolved), manual, ref='refs/heads/releases/ios/1.2')
        plan.resolve_recovery(resolved, manual, ref='refs/heads/main')
        self.assertEqual(resolved['recovery_kind'], 'standard')
        self.assertNotEqual(resolved['recovery_kind'], 'tag-cloud')


class TagRecoveryProducerChainTests(unittest.TestCase):
    def setUp(self):
        import ios_manual_delivery as recovery
        from test_ios_durable import action

        self.action = action
        self.durable = action.durable
        self.recovery = recovery
        self.claim = {
            'status': 'claimed',
            'tag': 'candidate/ios/v1.2.0.201-alpha',
            'version': '1.2.0',
            'build': '201',
            'channel': 'alpha',
            'signingMode': 'manual',
            'runId': '10',
            'attempt': '1',
            'sourceSha': SHA,
            'sourceTree': TREE,
            'line': 'main',
        }
        self.start = {
            'schema': recovery.SCHEMA,
            'kind': 'standard',
            'run_id': '10',
            'attempt': '1',
            'version': '1.2.0',
            'build': '201',
            'profile': 'alpha',
            'source': dict(SOURCE),
            'runner': 'mac-1',
            'host_sha256': '3' * 64,
            'signing_sha256': '1' * 64,
            'archive_settings_sha256': '2' * 64,
            'input_sha256': None,
        }
        self.recovered = {
            **self.start,
            'run_id': '20',
            'attempt': '1',
            'original_run': '10',
        }
        self.push_run = {
            'id': 10,
            'run_attempt': 1,
            'event': 'push',
            'head_branch': self.claim['tag'],
            'status': 'completed',
            'conclusion': 'failure',
            'path': '.github/workflows/ios-delivery.yml',
            'head_sha': SHA,
            'repository': {'id': self.durable.REPOSITORY_ID},
            'head_repository': {'id': self.durable.REPOSITORY_ID},
        }
        self.recovery_run = {
            'id': 20,
            'run_attempt': 1,
            'event': 'workflow_dispatch',
            'head_branch': 'main',
            'display_title': f'iOS Delivery {recovery.RECOVERY} 1.2.0(201)',
            'status': 'completed',
            'conclusion': 'success',
            'path': '.github/workflows/ios-delivery.yml',
            'head_sha': SHA,
            'repository': {'id': self.durable.REPOSITORY_ID},
            'head_repository': {'id': self.durable.REPOSITORY_ID},
        }

    def test_accepts_direct_and_valid_replacement_chain(self):
        self.assertEqual(self.durable.tag_producer(self.claim), ('10', '1', False))
        self.assertEqual(self.durable.tag_producer(self.claim, self.start, self.recovered), ('20', '1', True))
        self.assertTrue(self.durable.valid_tag_run(self.claim, self.push_run, '10', '1'))
        self.assertTrue(self.durable.valid_tag_run(self.claim, self.recovery_run, '20', '1', recovered=True))

    def test_rejects_invalid_replacement_chain_records(self):
        cases = [
            ({**self.claim, 'signingMode': 'cloud'}, self.start, self.recovered),
            ({**self.claim, 'line': 'releases/ios/1.0'}, self.start, self.recovered),
            ({**self.claim, 'status': 'retired'}, self.start, self.recovered),
            (self.claim, None, self.recovered),
            (self.claim, {**self.start, 'run_id': '11'}, self.recovered),
            (self.claim, {**self.start, 'attempt': '2'}, self.recovered),
            (self.claim, {**self.start, 'kind': 'private-alpha'}, self.recovered),
            (self.claim, self.start, {**self.recovered, 'original_run': '11'}),
            (self.claim, self.start, {**self.recovered, 'run_id': '10'}),
            (self.claim, self.start, {**self.recovered, 'attempt': '0'}),
            (self.claim, self.start, {**self.recovered, 'attempt': '2'}),
            (self.claim, self.start, {**self.recovered, 'schema': 'other'}),
            (self.claim, self.start, {**self.recovered, 'source': {'sha': 'c' * 40, 'tree': TREE}}),
            (self.claim, self.start, {**self.recovered, 'signing_sha256': '9' * 64}),
            (self.claim, self.start, {**self.recovered, 'archive_settings_sha256': '8' * 64}),
            (self.claim, self.start, {**self.recovered, 'runner': 'mac-2'}),
            (self.claim, self.start, {**self.recovered, 'host_sha256': '4' * 64}),
            (self.claim, {**self.start, 'version': '1.2.1'}, {**self.recovered, 'version': '1.2.1'}),
            (self.claim, {**self.start, 'build': '202'}, {**self.recovered, 'build': '202'}),
            (self.claim, self.start, {**self.recovered, 'version': '1.2.1'}),
            (self.claim, self.start, {**self.recovered, 'build': '202'}),
            (self.claim, {**self.start, 'input_sha256': 'e' * 64}, {**self.recovered, 'input_sha256': 'e' * 64}),
            (self.claim, self.start, {**self.recovered, 'input_sha256': 'e' * 64}),
        ]
        for field in ('runner', 'host_sha256', 'signing_sha256', 'archive_settings_sha256'):
            cases.append((self.claim, {**self.start, field: ''}, {**self.recovered, field: ''}))
            cases.append((self.claim, {**self.start, field: None}, {**self.recovered, field: None}))
        for claim, start, recovered in cases:
            with self.assertRaises(ValueError):
                self.durable.tag_producer(claim, start, recovered)

    def test_rejects_mismatched_push_and_recovery_runs(self):
        for mutation in (
            {'id': 11},
            {'run_attempt': 2},
            {'run_attempt': True},
            {'head_sha': 'c' * 40},
            {'repository': {'id': 999}},
            {'head_repository': None},
            {'path': '.github/workflows/ios-delivery-full.yml'},
            {'event': 'workflow_dispatch'},
            {'head_branch': 'main'},
            {'status': 'in_progress'},
        ):
            self.assertFalse(self.durable.valid_tag_run(self.claim, {**self.push_run, **mutation}, '10', '1'))
        self.assertFalse(self.durable.valid_tag_run(self.claim, {**self.push_run, 'id': 11}, '11', '1'))
        for mutation in (
            {'id': 21},
            {'run_attempt': 2},
            {'head_sha': 'c' * 40},
            {'repository': {'id': 999}},
            {'head_repository': {'id': 999}},
            {'path': '.github/workflows/ios-delivery-full.yml'},
            {'event': 'push'},
            {'head_branch': 'releases/ios/1.0'},
            {'display_title': 'iOS Delivery Package and upload 1.2.0(201)'},
            {'status': 'in_progress'},
        ):
            self.assertFalse(
                self.durable.valid_tag_run(self.claim, {**self.recovery_run, **mutation}, '20', '1', recovered=True))
        self.assertFalse(self.durable.valid_tag_run(
            self.claim, {**self.recovery_run, 'run_attempt': 2}, '20', '2', recovered=True))
        self.assertFalse(self.durable.valid_tag_run(self.claim, None, '20', '1', recovered=True))
        self.assertFalse(self.durable.valid_tag_run(
            self.claim, {**self.recovery_run, 'head_sha': 'c' * 40}, '20', '1', recovered=True, sha='c' * 40))
        self.assertFalse(self.durable.valid_tag_run(
            {**self.claim, 'signingMode': 'cloud'}, self.recovery_run, '20', '1', recovered=True))

    def test_tag_terminal_accepts_replacement_and_rejects_stale_or_unchained(self):
        manifest_sha = 'c' * 64
        ipa_sha = 'd' * 64
        origin = {
            'repository': self.durable.REPOSITORY,
            'runId': 20,
            'attempt': 1,
            'runIdLocal': 'ios-gh-20-1',
            'sourceSha': SHA,
            'sourceTree': TREE,
            'manifestSha256': manifest_sha,
        }
        package = {
            'origin': origin,
            'version': '1.2.0',
            'build': '201',
            'profile': 'alpha',
            'signingMode': 'manual',
            'ipa': {'sha256': ipa_sha},
        }
        terminal = {'ok': True}
        intent = {'parameters': {'uploadRun': '20'}}
        records = {
            ('package', 'k'): package,
            ('upload-result', 'k'): terminal,
            ('upload-start', 'k'): intent,
            ('export-start', 'k'): self.start,
            ('archive-recovery', 'k'): self.recovered,
        }
        store = SimpleNamespace(application=self.durable.APPLICATION, read=lambda kind, item: records.get((kind, item)))
        env = {
            'RELEASE_VERSION': '1.2.0',
            'RELEASE_BUILD': '201',
            'RELEASE_PROFILE': 'alpha',
            'RELEASE_MANIFEST_SHA256': manifest_sha,
            'GITHUB_REF': 'refs/heads/main',
            'PACKAGE_RUN_ID': '20',
            'UPLOAD_RUN_ID': '20',
        }
        calls = []
        tools = SimpleNamespace(verify_upload=lambda *args, **kwargs: calls.append(kwargs['parameters']))
        with (patch.dict(os.environ, env, clear=True),
              patch.object(self.action, 'source', return_value=(SHA, TREE)),
              patch.object(self.action, 'tag_tools', return_value=tools)):
            self.assertEqual(self.action.tag_terminal(store, 'k', self.claim, origin), terminal)
            self.assertEqual(self.action.tag_terminal(store, 'k', self.claim, origin, ('20', '1')), terminal)
            expected = {
                'manualDeliverySchema': self.recovery.SCHEMA,
                'producerRun': '20',
                'producerAttempt': '1',
                'uploadRun': '20',
                'uploadAttempt': '1',
                'ipaSha256': ipa_sha,
                'inputSha256': None,
            }
            self.assertEqual(calls, [expected, expected])
            stale = {**origin, 'runId': 10, 'attempt': 1, 'runIdLocal': 'ios-gh-10-1'}
            records[('package', 'k')] = {**package, 'origin': stale}
            with patch.dict(os.environ, {'PACKAGE_RUN_ID': '10'}):
                with self.assertRaises(ValueError):
                    self.action.tag_terminal(store, 'k', self.claim, stale)
            records[('package', 'k')] = package
            records.pop(('archive-recovery', 'k'))
            with self.assertRaises(ValueError):
                self.action.tag_terminal(store, 'k', self.claim, origin)


class CloudWorkflowTests(unittest.TestCase):
    def setUp(self):
        from test_ios_durable import ProductAPI, action, durable
        self.action = action
        self.api = ProductAPI()
        self.store = Records(self.api, durable.REPOSITORY_ID, durable.APPLICATION)
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        now = datetime.now(timezone.utc)
        profile = 'beta' if self._testMethodName.startswith('test_beta') else 'alpha'
        name = 'candidate/ios/v1.2.0.201-' + profile
        self.env = dict(ENV, GITHUB_EVENT_NAME='workflow_dispatch', GITHUB_REF='refs/heads/main',
                        GITHUB_RUN_ID='11', GITHUB_RUN_ATTEMPT='1', GITHUB_SHA=SHA, GITHUB_REPOSITORY=durable.REPOSITORY,
                        PACKAGE_RUN_ID='10', RELEASE_TAG=name, RELEASE_TAG_OBJECT=SHA, RELEASE_VERSION='1.2.0', RELEASE_BUILD='201',
                        RELEASE_PROFILE=profile, SOURCE_ATTEMPT='1', RELEASE_STAGE='upload', IMPORT_KIND='tag-cloud',
                        RELEASE_RUN_ID='ios-gh-11-1', RELEASE_DESTINATION='testflight')
        self.api.run.update(event='push', head_branch=name, created_at=now.isoformat())
        self.api.refs['heads/main'] = self.api.refs['tags/' + name] = {'object': {'sha': SHA}}
        self.api.artifact.update(expires_at=(now + timedelta(days=29)).isoformat(), workflow_run=dict(id=10))
        self.key = tag.claim_build(self.store, application=durable.APPLICATION, version='1.2.0', build='201',
                                   channel=profile, external_groups='Outside', tag=name, source=SOURCE, run_id='10', attempt='1', asc_max=200,
                                   public_refs=[], groups='Internal', line_name='main', lines=LINES, tag_object=SHA)['allocation']
        directory = self.root/'original'
        directory.mkdir()
        assets = []
        self.proof = dict(source=SOURCE, version='1.2.0', build='201', absentBeforeExport=True,
                          observedAt=now.isoformat(), capturedAt=now.isoformat(), reservations=[])
        if self._testMethodName == 'test_c2_exact_sealed_reservation':
            self.proof['reservations'].append(dict(id='b155cd7e-17a1-41a9-9749-6ba2a58b9ea6', createdDate=now.isoformat()))
        for member in ['app.ipa', *sorted(action.transport.CLOUD_EVIDENCE)]:
            data = json.dumps(self.proof).encode() if member == 'cloud-upload-reservation.json' else b'fixture'
            (directory/member).write_bytes(data)
            assets.append(dict(name=member, size=len(data), sha256=action.transport.digest(directory/member)))
        manifest = dict(repository=durable.REPOSITORY, source=dict(SOURCE, dirty=False), platform='ios',
                        applicationId='com.gcsa.aegis', format='ipa', version='1.2.0', build='201', profile=profile,
                        assets=assets, details=dict(signingMode='cloud', cloudReservation='cloud-upload-reservation.json'))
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
                           version='1.2.0', build='201', profile=profile, manifestSha256=digest, parameters={})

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
              patch.object(action, 'run', side_effect=self._invoke_tag_distribute_start) as runner):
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
        for obj, patch_values in [(self.api.run, dict(event='workflow_dispatch')), (self.api.artifact, dict(digest=None)), (self.env, dict(PACKAGE_RUN_ID='99')),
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
        self.assertEqual(tag.recover_cloud(self.store, self.env, self.apple), 'recheck')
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


        self.full_distribution('Internal')

    def full_distribution(self, group, external=False):
        action = self.action
        token = tag.uploaded_receipt(self.store, self.env)
        values = plan.normalize('workflow_dispatch', 'refs/heads/main',
                                dict(operation='Distribute external' if external else 'Distribute internal',
                                     source=token, groups=group), mode='full')
        self.assertEqual(values['upload_run_id'], '10')
        env = dict(self.env, IMPORT_KIND='store', RELEASE_STAGE=values['operation'], RELEASE_TAG='',
                   GITHUB_JOB='tag-beta-recovery' if external else 'store', RELEASE_DESTINATION=values['destination'],
                   RELEASE_GROUPS=values['groups'], UPLOAD_RUN_ID=values['upload_run_id'],
                   AEGIS_IOS_TAG_BETA_EXTERNAL_GROUPS='Outside')
        def download(args, stdout, **kwargs):
            stdout.write(self.payload)
            return SimpleNamespace(returncode=0)
        protected = dict(id=55, name='aegis-ios-tag-beta-external')
        reviewer = dict(id=77)
        def api(path):
            if path.startswith('environments/'):
                return dict(protected, protection_rules=[dict(type='required_reviewers',
                            reviewers=[dict(type='User', reviewer=dict(id=77))])])
            if path.endswith('/approvals'):
                return [dict(state='approved', user=reviewer, environments=[protected])]
            return self.api.request(path)
        with (patch.dict(os.environ, env, clear=True), patch.object(action, 'ROOT', self.root),
              patch.object(action, 'source', return_value=(SHA, TREE)), patch.object(action, 'api', side_effect=api),
              patch.object(action.durable, 'records', return_value=self.store), patch.object(action, 'output') as out,
              patch.object(action, 'run', side_effect=self._invoke_tag_distribute_start) as runner,
              patch.object(action.subprocess, 'run', side_effect=download)):
            action.import_package()
            path = action.directory()/'apple-upload-result.json'
            self.assertEqual(json.loads(path.read_text()), self.store.read('upload-result', self.key))
            if external:
                out.assert_any_call('tag_external', 'true')
                for change in [dict(GITHUB_JOB='store'), dict(RELEASE_GROUPS='Other'),
                               dict(AEGIS_IOS_TAG_BETA_EXTERNAL_GROUPS='Other'), dict(AEGIS_IOS_TAG_DELIVERY_CHANNELS='')]:
                    with patch.dict(os.environ, change), self.assertRaises(ValueError):
                        action.stage()
                with patch.dict(reviewer, id=88), self.assertRaises(ValueError):
                    action.stage()
            action.stage()
            self.assertIn('distribute', runner.call_args.args)
            path.write_text('{}')
            with self.assertRaises(ValueError):
                action.stage()
            runner.assert_called_once()

    def test_beta_failed_push_restores_terminal_and_requires_protected_approval(self):
        self.store.create('upload-start', self.key, self.intent)
        self.store.create('upload-result', self.key, dict(intent=self.intent, completedAt=self.apple['observedAt'],
                          durableRecordSchema='ios-product-delivery-v1', result=dict(appId=self.store.application,
                          status='uploaded_processing_unverified', reviewSubmitted=False)))
        self.assertEqual(tag.recover_cloud(self.store, self.env, self.apple), 'status')
        self.full_distribution('Outside', external=True)

    def test_require_external_groups_normalizes_release_groups(self):
        from unittest.mock import patch

        claim = {'channel': 'beta', 'externalGroups': 'Beta A,Beta B'}
        env = {
            'AEGIS_IOS_TAG_BETA_EXTERNAL_GROUPS': ' Beta A , Beta B ',
            'AEGIS_IOS_TAG_DELIVERY_CHANNELS': 'beta',
            'RELEASE_GROUPS': '  Beta A,  Beta B  ',
        }
        with patch.dict('os.environ', env, clear=False):
            self.action.require_external_groups(claim)
        for groups in ('Beta A, Beta C', 'Beta B, Beta A', 'Beta A, Beta A', 'Beta A, Beta B, Beta A'):
            with patch.dict('os.environ', {**env, 'RELEASE_GROUPS': groups}, clear=False):
                with self.assertRaises(ValueError):
                    self.action.require_external_groups(claim)

    def _tag_distribution_env(self):
        self.store.create('upload-start', self.key, self.intent)
        self.store.create('upload-result', self.key, dict(intent=self.intent, completedAt=self.apple['observedAt'],
                          durableRecordSchema='ios-product-delivery-v1', result=dict(appId=self.store.application,
                          status='uploaded_processing_unverified', reviewSubmitted=False)))
        claim = self.store.read('tag-delivery', self.key)
        package = self.store.read('package', self.key)
        token = tag.uploaded_receipt(self.store, self.env)
        values = plan.normalize('workflow_dispatch', 'refs/heads/main',
                                dict(operation='Distribute internal', source=token, groups=claim['groups']), mode='full')
        internal = dict(self.env, IMPORT_KIND='store', RELEASE_STAGE=values['operation'], RELEASE_TAG='',
                        GITHUB_JOB='store', RELEASE_DESTINATION=values['destination'], RELEASE_GROUPS=values['groups'],
                        UPLOAD_RUN_ID=values['upload_run_id'], RELEASE_RUN_ID=package['origin']['runIdLocal'],
                        AEGIS_IOS_TAG_BETA_EXTERNAL_GROUPS='Outside')
        pushed = dict(internal, GITHUB_EVENT_NAME='push', GITHUB_JOB='tag-distribute', GITHUB_RUN_ATTEMPT='1',
                      GITHUB_RUN_ID=claim['runId'], GITHUB_SHA=claim['sourceSha'], RELEASE_TAG=claim['tag'],
                      RELEASE_TAG_OBJECT=claim['tagObject'], RELEASE_LINE=claim['line'], RELEASE_PROFILE=claim['channel'],
                      RELEASE_VERSION=claim['version'], RELEASE_BUILD=claim['build'], RELEASE_GROUPS=claim['groups'],
                      RELEASE_MANIFEST_SHA256=package['origin']['manifestSha256'])
        external = dict(internal, GITHUB_JOB='tag-beta-recovery', RELEASE_DESTINATION='testflight-external',
                        RELEASE_GROUPS='Outside')
        pushed_external = dict(pushed, GITHUB_JOB='tag-beta-external', RELEASE_DESTINATION='testflight-external',
                               RELEASE_GROUPS='Outside')
        return claim, internal, pushed, external, pushed_external

    def _invoke_tag_distribute_start(self, *args, environment=None, **kwargs):
        if environment and environment.get('RELEASE_TAG_DISTRIBUTE_START') == 'true':
            with patch.dict(os.environ, environment, clear=True):
                self.action.tag_distribute_start()

    def _run_tag_distribution_context(self, env):
        action = self.action
        protected = dict(id=55, name='aegis-ios-tag-beta-external')
        def download(args, stdout, **kwargs):
            stdout.write(self.payload)
            return SimpleNamespace(returncode=0)
        def api(path):
            if path.startswith('environments/'):
                return dict(protected, protection_rules=[dict(type='required_reviewers',
                            reviewers=[dict(type='User', reviewer=dict(id=77))])])
            if path.endswith('/approvals'):
                return [dict(state='approved', user=dict(id=77), environments=[protected])]
            return self.api.request(path)
        self.enterContext(patch.dict(os.environ, env, clear=True))
        self.enterContext(patch.object(action, 'ROOT', self.root))
        self.enterContext(patch.object(action, 'source', return_value=(SHA, TREE)))
        self.enterContext(patch.object(action, 'api', side_effect=api))
        self.enterContext(patch.object(action.durable, 'records', return_value=self.store))
        self.enterContext(patch.object(action, 'output'))
        runner = self.enterContext(patch.object(action, 'run', side_effect=self._invoke_tag_distribute_start))
        self.enterContext(patch.object(action.subprocess, 'run', side_effect=download))
        action.import_package()
        return action, runner

    def test_beta_tag_distribute_guards_reject_replay_and_isolate_routes(self):
        claim, internal, pushed, external, pushed_external = self._tag_distribution_env()
        action, runner = self._run_tag_distribution_context(internal)
        with patch.dict(os.environ, pushed, clear=True):
            action.stage()
        runner.assert_called_once()
        internal_start = self.store.read('tag-distribute-internal-start', self.key)
        self.assertIsNotNone(internal_start)
        self.assertEqual((internal_start['route'], internal_start['event'], internal_start['runId']),
                         ('internal', 'push', claim['runId']))
        self.assertEqual(self.store.read('tag-distribute-internal-result', self.key),
                         dict(intent=internal_start, status='completed'))
        with self.assertRaisesRegex(ValueError, 'Allocation already recorded'):
            action.stage()
        runner.assert_called_once()
        def lost_reply(*args, **kwargs):
            self._invoke_tag_distribute_start(*args, **kwargs)
            raise RuntimeError('lost response')
        runner.side_effect = lost_reply
        pushed_external['RELEASE_GROUPS'] = '\u00a0Outside\u00a0'
        with patch.dict(os.environ, pushed_external, clear=True), self.assertRaises(RuntimeError):
            action.stage()
        self.assertEqual(runner.call_count, 2)
        call_args = runner.call_args.args
        self.assertEqual(call_args[call_args.index('--groups') + 1], 'Outside')
        external_start = self.store.read('tag-distribute-external-start', self.key)
        self.assertIsNotNone(external_start)
        self.assertEqual((external_start['route'], external_start['job']), ('external', 'tag-beta-external'))
        self.assertIsNone(self.store.read('tag-distribute-external-result', self.key))
        runner.side_effect = self._invoke_tag_distribute_start
        with (patch.dict(os.environ, external, clear=True),
              self.assertRaisesRegex(ValueError, 'Allocation already recorded')):
            action.stage()
        self.assertEqual(runner.call_count, 2)
        self.assertIsNone(self.store.read('tag-distribute-external-result', self.key))

    def test_tag_distribute_start_record_response_loss_rejects_replay(self):
        _, internal, pushed, _, _ = self._tag_distribution_env()
        action, runner = self._run_tag_distribution_context(internal)
        orig_request = self.store.api.request
        def drop_ref(*args, **kwargs):
            result = orig_request(*args, **kwargs)
            if args and args[0] == 'git/refs':
                raise RuntimeError('lost response')
            return result
        with (patch.dict(os.environ, pushed, clear=True),
              patch.object(self.store.api, 'request', side_effect=drop_ref),
              self.assertRaises(RuntimeError)):
            action.stage()
        runner.assert_called_once()
        self.assertIsNotNone(self.store.read('tag-distribute-internal-start', self.key))
        self.assertIsNone(self.store.read('tag-distribute-internal-result', self.key))
        with self.assertRaisesRegex(ValueError, 'Allocation already recorded'):
            action.stage()
        runner.assert_called_once()

    def test_tag_distribute_missing_group_before_start_allows_retry(self):
        claim, internal, pushed, _, _ = self._tag_distribution_env()
        action, runner = self._run_tag_distribution_context(internal)
        runner.side_effect = ValueError('TestFlight group missing or ambiguous')
        with patch.dict(os.environ, pushed, clear=True), self.assertRaisesRegex(ValueError, 'group missing'):
            action.stage()
        runner.assert_called_once()
        self.assertIsNone(self.store.read('tag-distribute-internal-start', self.key))
        self.assertIsNone(self.store.read('tag-distribute-internal-result', self.key))
        runner.side_effect = None
        with patch.dict(os.environ, pushed, clear=True), self.assertRaisesRegex(ValueError, 'start record'):
            action.stage()
        self.assertEqual(runner.call_count, 2)
        self.assertIsNone(self.store.read('tag-distribute-internal-start', self.key))
        self.assertIsNone(self.store.read('tag-distribute-internal-result', self.key))
        runner.side_effect = self._invoke_tag_distribute_start
        with patch.dict(os.environ, pushed, clear=True):
            action.stage()
        self.assertEqual(runner.call_count, 3)
        start = self.store.read('tag-distribute-internal-start', self.key)
        self.assertIsNotNone(start)
        self.assertEqual((start['route'], start['event'], start['runId']), ('internal', 'push', claim['runId']))
        self.assertEqual(self.store.read('tag-distribute-internal-result', self.key),
                         dict(intent=start, status='completed'))

    def _run_record(self, run_id, title, path, *, branch='main', sha=SHA, event='workflow_dispatch',
                    status='completed', conclusion='failure', attempt=1):
        rid = self.action.durable.REPOSITORY_ID
        return dict(id=run_id, display_title=title, path=path, head_branch=branch, head_sha=sha, event=event,
                    status=status, conclusion=conclusion, run_attempt=attempt,
                    repository=dict(id=rid), head_repository=dict(id=rid))

    def _actions_api(self, workflow_runs, records, jobs=None):
        jobs = jobs or {}
        reads = {key: list(value) if isinstance(value, list) else value for key, value in records.items()}

        def fake(path):
            if path.startswith('actions/workflows/'):
                return dict(workflow_runs=list(workflow_runs.get(path.split('/', 3)[2], ())))
            if '/attempts/' in path:
                parts = path.split('/')
                entry = jobs.get((int(parts[2]), int(parts[4])), [])
                return entry if isinstance(entry, dict) else dict(total_count=len(entry), jobs=entry)
            if path.startswith('actions/runs/'):
                entry = reads[int(path.split('/')[2])]
                if isinstance(entry, list):
                    return entry.pop(0) if len(entry) > 1 else entry[0]
                return entry
            raise AssertionError(f'Unexpected API path: {path}')

        return fake

    def test_beta_prior_distribution_runs_retry_and_audience_guards(self):
        claim, internal, _, external, _ = self._tag_distribution_env()
        action = self.action
        token = tag.uploaded_receipt(self.store, self.env)
        digest = internal['RELEASE_MANIFEST_SHA256']
        full_path = '.github/workflows/ios-delivery-full.yml'
        internal_env = dict(internal, GITHUB_RUN_ID='13')
        external_env = dict(external, GITHUB_RUN_ID='13')
        state_run = int(internal['UPLOAD_RUN_ID'])
        ran_store = [dict(name='store', run_id=12, run_attempt=1, head_sha=SHA, status='completed',
                          conclusion='failure', steps=[dict(name='Stage', status='completed', conclusion='failure')])]
        skipped_store = dict(name='store', run_id=12, run_attempt=1, head_sha=SHA, status='completed',
                             conclusion='skipped', steps=[])
        ran_external = dict(name='tag-beta-recovery', run_id=12, run_attempt=1, head_sha=SHA, status='completed',
                            conclusion='failure', steps=[dict(name='Stage', status='completed', conclusion='failure')])

        def check(run_env, rec, *, wf='ios-delivery-full.yml', stage='distribute', state=state_run,
                  claim_arg=claim, job_list=ran_store, records_seq=None):
            api_fn = self._actions_api({wf: [rec]}, {12: records_seq or rec}, {(12, 1): job_list})
            with (patch.dict(os.environ, run_env, clear=True), patch.object(action, 'api', api_fn),
                  patch.object(action.durable, 'records', return_value=self.store)):
                action.check_prior_stage_runs(stage, state, tag_claim=claim_arg)

        base = self._run_record(12, f'iOS Delivery Distribute internal {token}', full_path)
        check(internal_env, base)
        check(internal_env, dict(base, display_title=f'iOS Delivery 内测分发 / Distribute internal {token}'))
        maint_claim = dict(claim, line='releases/ios/1.0')
        maint_env = dict(internal_env, GITHUB_REF='refs/heads/releases/ios/1.0')
        check(maint_env, dict(base, head_branch='releases/ios/1.0'), claim_arg=maint_claim)
        with self.assertRaisesRegex(ValueError, 'Earlier identical stage run'):
            check(maint_env, base, claim_arg=maint_claim)
        with self.assertRaisesRegex(ValueError, 'Earlier identical stage run'):
            check(internal_env, base, claim_arg=None)

        bad_sha = 'c' * 40
        other_version = action.receipt_codec.encode('beta', '1.2.1', '201', '10', '10', '1', digest, uploaded=True)
        other_state = action.receipt_codec.encode('beta', '1.2.0', '201', '10', '9', '1', digest)
        bad_cases = [
            (dict(base, head_sha=bad_sha), 'ios-delivery-full.yml', [dict(ran_store[0], head_sha=bad_sha)]),
            (dict(base, head_branch='other'), 'ios-delivery-full.yml', ran_store),
            (dict(base, head_repository=dict(id=action.durable.REPOSITORY_ID + 1)), 'ios-delivery-full.yml', ran_store),
            (dict(base, head_repository=None), 'ios-delivery-full.yml', ran_store),
            (dict(base, path='.github/workflows/ios-delivery.yml'), 'ios-delivery-full.yml', ran_store),
            (base, 'ios-delivery.yml', ran_store),
            (dict(base, event='push'), 'ios-delivery-full.yml', ran_store),
            (dict(base, run_attempt=2), 'ios-delivery-full.yml', ran_store),
            (dict(base, status='in_progress', conclusion=None), 'ios-delivery-full.yml', ran_store),
            (dict(base, conclusion='success'), 'ios-delivery-full.yml', ran_store),
            (dict(base, display_title=f'iOS Delivery distribute {digest}'), 'ios-delivery-full.yml', ran_store),
            (dict(base, display_title=f'iOS Delivery Distribute internal {other_version}'), 'ios-delivery-full.yml', ran_store),
            (dict(base, display_title=f'iOS Delivery Distribute internal {other_state}'), 'ios-delivery-full.yml', ran_store),
        ]
        for bad_rec, wf, bad_jobs in bad_cases:
            with self.assertRaisesRegex(ValueError, 'Earlier identical stage run'):
                check(internal_env, bad_rec, wf=wf, job_list=bad_jobs)
        with self.assertRaisesRegex(ValueError, 'Earlier identical stage run'):
            check(internal_env, base, records_seq=[base, dict(base, run_attempt=2, status='in_progress')])
        meta_rec = self._run_record(12, f'iOS Delivery Metadata {token}', full_path)
        with self.assertRaisesRegex(ValueError, 'Earlier identical stage run'):
            check(dict(internal_env, RELEASE_STAGE='metadata'), meta_rec, stage='metadata')

        self.store.create('tag-distribute-internal-start', self.key, dict(route='internal'))
        with self.assertRaisesRegex(ValueError, 'Earlier identical stage run'):
            check(internal_env, base)
        self.store.create('tag-distribute-internal-result', self.key, dict(status='completed'))
        succeeded_internal = dict(base, conclusion='success', head_sha='d' * 40)
        check(external_env, succeeded_internal)
        check(dict(external_env, UPLOAD_RUN_ID='14'), succeeded_internal, state=14)
        with self.assertRaisesRegex(ValueError, 'Earlier identical stage run'):
            check(external_env, dict(succeeded_internal, head_branch='other'))
        with self.assertRaisesRegex(ValueError, 'Earlier identical stage run'):
            check(external_env, succeeded_internal, claim_arg=None)

        failed_ext = self._run_record(12, f'iOS Delivery Distribute external {token}', full_path)
        check(external_env, failed_ext, job_list=[skipped_store, ran_external])
        self.store.create('tag-distribute-external-result', self.key, dict(status='completed'))
        with self.assertRaisesRegex(ValueError, 'Earlier identical stage run'):
            check(external_env, failed_ext, job_list=[skipped_store, ran_external])

    def test_cloud_recovery_prior_upload_runs_and_guards(self):
        from test_ios_durable import ProductAPI
        action = self.action
        claim = self.store.read('tag-delivery', self.key)
        package = self.store.read('package', self.key)
        title = f'iOS Delivery {action.recovery.RECOVERY} 1.2.0(201)'
        path = '.github/workflows/ios-delivery.yml'
        env = dict(self.env, GITHUB_RUN_ID='12')
        upload_step = 'Upload only the verified original IPA'

        def cloud_jobs(*, steps=None, sha=SHA, job_name='tag-cloud-upload', extra=()):
            if steps is None:
                steps = [
                    dict(name='Verify and import the immutable original without Apple credentials',
                         status='completed', conclusion='success'),
                    dict(name='Recheck exact Apple absence immediately before recovery',
                         status='completed', conclusion='failure'),
                    dict(name=upload_step, status='completed', conclusion='skipped'),
                ]
            return [
                dict(name='admission', run_id=11, run_attempt=1, head_sha=sha, status='completed', conclusion='success', steps=[]),
                dict(name='tag-cloud-recovery', run_id=11, run_attempt=1, head_sha=sha, status='completed', conclusion='success', steps=[]),
                dict(name=job_name, run_id=11, run_attempt=1, head_sha=sha, status='completed', conclusion='failure', steps=steps),
                dict(name='store', run_id=11, run_attempt=1, head_sha=sha, status='completed', conclusion='skipped', steps=[]),
                *extra,
            ]

        def run_check(run_env, rec, job_entry, *, wf='ios-delivery.yml', cloud_tag=claim,
                      store=self.store, via_source=False, records_seq=None):
            current_rec = self._run_record(12, title, path, status='in_progress', conclusion=None)
            api_fn = self._actions_api({wf: [rec]}, {11: records_seq or rec, 12: current_rec}, {(11, 1): job_entry})
            tools = SimpleNamespace(
                cloud_origin=lambda s, e: (self.key, cloud_tag, package, self.api.run),
                verify_cloud_source=lambda *a: None,
                release_identity=tag.release_identity,
            )
            with patch.dict(os.environ, run_env, clear=True), patch.object(action, 'api', api_fn):
                if via_source:
                    with (patch.object(action, 'tag_tools', return_value=tools),
                          patch.object(action, 'source', return_value=(SHA, TREE)),
                          patch.object(action, 'run')):
                        return action.cloud_upload_source(store)
                with patch.object(action.durable, 'records', return_value=store):
                    action.check_new_upload_runs(('10',), cloud_tag=cloud_tag)

        base = self._run_record(11, title, path)
        self.assertEqual(run_check(env, base, cloud_jobs(), via_source=True), package)
        maint_claim = dict(claim, line='releases/ios/1.0')
        maint_env = dict(env, GITHUB_REF='refs/heads/releases/ios/1.0', RELEASE_LINE='releases/ios/1.0')
        maint_rec = self._run_record(11, title, path, branch='releases/ios/1.0')
        self.assertEqual(run_check(maint_env, maint_rec, cloud_jobs(), cloud_tag=maint_claim, via_source=True), package)
        run_check(maint_env, base, cloud_jobs(), cloud_tag=maint_claim)
        with self.assertRaisesRegex(ValueError, 'Earlier upload'):
            run_check(maint_env, dict(base, head_branch='releases/ios/1.1'), cloud_jobs(), cloud_tag=maint_claim)
        with self.assertRaisesRegex(ValueError, 'Earlier upload'):
            run_check(env, base, cloud_jobs(), cloud_tag=None)
        with self.assertRaisesRegex(ValueError, 'Earlier upload'):
            run_check(dict(env, GITHUB_REF='refs/heads/feature/x'), dict(base, head_branch='feature/x'),
                      cloud_jobs(), cloud_tag=dict(claim, line='feature/x'))

        bad_jobs_cases = [
            cloud_jobs(steps=[dict(name='Recheck exact Apple absence immediately before recovery',
                                   status='completed', conclusion='failure')]),
            cloud_jobs(steps=[]),
            cloud_jobs(steps=[dict(name=upload_step, status='in_progress', conclusion='skipped')]),
            cloud_jobs(steps=[dict(name=upload_step, status='completed', conclusion='skipped')] * 2),
            dict(total_count=9, jobs=cloud_jobs()),
            cloud_jobs(job_name='Wrapper / tag-cloud-upload'),
            cloud_jobs(extra=(cloud_jobs()[2],)),
            cloud_jobs(steps=[dict(name=upload_step, status='completed', conclusion='failure')]),
            cloud_jobs(steps=[dict(name=upload_step, status='completed', conclusion='success')]),
            cloud_jobs(steps=[dict(name=upload_step, status='completed', conclusion='cancelled')]),
            cloud_jobs(extra=(dict(name='ios-package', run_id=11, run_attempt=1, head_sha=SHA,
                                   status='completed', conclusion='success',
                                   steps=[dict(name='Build', status='completed', conclusion='success')]),)),
            cloud_jobs(extra=(dict(name='upload-new', run_id=11, run_attempt=1, head_sha=SHA,
                                   status='completed', conclusion='cancelled', steps=[]),)),
        ]
        for bad_jobs in bad_jobs_cases:
            with self.assertRaisesRegex(ValueError, 'Earlier upload'):
                run_check(env, base, bad_jobs)

        bad_sha = 'c' * 40
        bad_records = [
            (dict(base, head_sha=bad_sha), 'ios-delivery.yml', cloud_jobs(sha=bad_sha)),
            (dict(base, head_branch='releases/ios/1.0'), 'ios-delivery.yml', cloud_jobs()),
            (dict(base, head_branch='feature/x'), 'ios-delivery.yml', cloud_jobs()),
            (dict(base, head_repository=dict(id=action.durable.REPOSITORY_ID + 1)), 'ios-delivery.yml', cloud_jobs()),
            (dict(base, path='.github/workflows/ios-delivery-full.yml'), 'ios-delivery.yml', cloud_jobs()),
            (base, 'ios-delivery-full.yml', cloud_jobs()),
            (dict(base, event='push'), 'ios-delivery.yml', cloud_jobs()),
            (dict(base, run_attempt=2), 'ios-delivery.yml', cloud_jobs()),
            (dict(base, status='in_progress', conclusion=None), 'ios-delivery.yml', cloud_jobs()),
            (dict(base, conclusion='success'), 'ios-delivery.yml', cloud_jobs()),
            (dict(base, display_title='iOS Delivery Package and upload 1.2.0(201)'), 'ios-delivery.yml', cloud_jobs()),
        ]
        for bad_rec, wf, jobs in bad_records:
            with self.assertRaisesRegex(ValueError, 'Earlier upload'):
                run_check(env, bad_rec, jobs, wf=wf)
        with self.assertRaisesRegex(ValueError, 'Earlier upload'):
            run_check(env, base, cloud_jobs(), records_seq=[base, dict(base, run_attempt=2, status='in_progress')])

        self.store.create('upload-start', self.key, self.intent)
        with self.assertRaisesRegex(ValueError, 'Earlier upload'):
            run_check(env, base, cloud_jobs())
        result_only = Records(ProductAPI(), action.durable.REPOSITORY_ID, action.durable.APPLICATION)
        result_only.create('upload-result', self.key, dict(status='completed'))
        with self.assertRaisesRegex(ValueError, 'Earlier upload'):
            run_check(env, base, cloud_jobs(), store=result_only)

    def test_c2_exact_sealed_reservation(self):
        row = dict(id=self.proof['reservations'][0]['id'], state='AWAITING_UPLOAD', errors=[], buildId=None)
        apple = dict(self.apple, uploads=[row], verifiedReservation=self.proof)
        self.assertEqual(tag.recover_cloud(self.store, self.env, apple), 'upload')
        for change in [dict(uploads=[]), dict(uploads=[row, row]), dict(verifiedReservation=None),
                       dict(uploads=[dict(row, id='other')]), dict(uploads=[dict(row, state='COMPLETE')])]:
            with self.assertRaises(ValueError):
                tag.recover_cloud(self.store, self.env, dict(apple, **change))

    def test_c2x_expiry_or_digest_mismatch(self):
        for change in (dict(expired=True), dict(digest='sha256:' + '0'*64)):
            with patch.dict(self.api.artifact, change):
                self.assertEqual(tag.recover_cloud(self.store, self.env, self.apple), 'retire')
                self.assertEqual(self.store.read('tag-retired', self.key)['retireReason'], 'C2x')
                del self.api.refs[self.store.path('tag-retired', self.key)]

    def test_c2x_missing_requires_complete_inventory_and_transient_failure_never_retires(self):
        original = self.api.request
        def request(path, *args, **kwargs):
            if path == 'actions/artifacts/30':
                if not kwargs['missing']:
                    raise AssertionError()
                if failure:
                    raise TimeoutError()
                return None
            if path.endswith('/artifacts?per_page=100'):
                return dict(artifacts=[], total_count=count)
            return original(path, *args, **kwargs)
        with patch.object(self.api, 'request', side_effect=request):
            for failure, count, error in [(True, 0, TimeoutError), (False, 1, ValueError)]:
                with self.assertRaises(error):
                    tag.recover_cloud(self.store, self.env, self.apple)
                self.assertIsNone(self.store.read('tag-retired', self.key))
            count = 0
            self.assertEqual(tag.recover_cloud(self.store, self.env, self.apple), 'retire')

    def test_c3_independent_fresh_absences_one_hour_apart(self):
        self.store.create('upload-start', self.key, self.intent)
        now = datetime.now(timezone.utc)
        with patch.object(tag, 'datetime', wraps=datetime) as clock, patch.object(plan.recovery, 'datetime', wraps=datetime) as other:
            for seconds, run, route in [(0, '11', 'recheck'), (3599, '12', 'recheck'), (3600, '13', 'retire')]:
                instant = now + timedelta(seconds=seconds)
                clock.now.return_value = other.now.return_value = instant
                apple = dict(self.apple, observedAt=instant.isoformat())
                if seconds:
                    with self.assertRaises(ValueError):
                        tag.recover_cloud(self.store, self.env, apple)
                    with self.assertRaises(ValueError):
                        tag.recover_cloud(self.store, dict(self.env, GITHUB_RUN_ID=run), self.apple)
                self.assertEqual(tag.recover_cloud(self.store, dict(self.env, GITHUB_RUN_ID=run), apple), route)
        self.assertEqual([v['runId'] for v in self.store.read('tag-retired', self.key)['observations']], ['11', '13'])
        self.assertIsNone(self.store.read('upload-result', self.key))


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
