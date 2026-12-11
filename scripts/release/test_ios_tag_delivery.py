"""SDD v0.4 tag-delivery decisions. The current session model substitutes for the requested coder."""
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
    def state(self, **overrides):
        value = {
            'manual_schema': False, 'event': 'push', 'ref': ref('alpha'),
            'export_start': True, 'package': True, 'upload_start': False, 'upload_result': False,
            'artifact_valid': True, 'digest_matches': True, 'manifest_matches': True,
            'line_tip_sha': SHA, 'source_sha': SHA, 'head_sha': SHA,
            'apple_present': None, 'apple_checksum_matches': None, 'recheck_due': False,
        }
        value.update(overrides)
        return value

    def test_cloud_routes_do_not_upload_except_for_an_intact_c2(self):
        cases = {
            'C1': self.state(package=False),
            'C2': self.state(),
            'C2-digest': self.state(digest_matches=False),
            'C2-manifest': self.state(manifest_matches=False),
            'C2x': self.state(artifact_valid=False),
            'moved': self.state(line_tip_sha='c' * 40),
            'head': self.state(head_sha='d' * 40),
        }
        self.assertEqual(tag.classify_cloud(self.state(export_start=False))['route'], 'repush')
        self.assertEqual(tag.classify_cloud(cases['C1'])['route'], 'retire')
        self.assertTrue(tag.classify_cloud(cases['C2'])['upload'])
        for name in ('C2-digest', 'C2-manifest', 'C2x', 'moved', 'head'):
            decision = tag.classify_cloud(cases[name])
            self.assertEqual(decision['state'], 'C2x')
            self.assertFalse(decision['upload'])

    def test_c3_reconciles_only_a_matching_apple_build(self):
        matched = tag.classify_cloud(self.state(upload_start=True, apple_present=True, apple_checksum_matches=True))
        mismatch = tag.classify_cloud(self.state(upload_start=True, apple_present=True, apple_checksum_matches=False))
        absent = tag.classify_cloud(self.state(upload_start=True, apple_present=False))
        due = tag.classify_cloud(self.state(upload_start=True, apple_present=False, recheck_due=True))
        self.assertEqual((matched['route'], matched['write'], matched['upload']), ('reconcile', True, False))
        self.assertEqual((mismatch['route'], mismatch['write']), ('stop', False))
        self.assertEqual(absent['route'], 'wait')
        self.assertEqual(due['route'], 'retire')
        done = tag.classify_cloud(self.state(upload_start=True, upload_result=True))
        self.assertEqual(done['route'], 'status')

    def test_manual_schema_stays_manual_and_cloud_recovery_does_not_pin_a_runner(self):
        with self.assertRaisesRegex(ValueError, 'Manual recovery'):
            tag.classify_cloud(self.state(manual_schema=True))
        store = Records(FakeGitHub(), 123, '456')
        tag.claim_build(
            store, application='456', version='1.2.0', build='201', channel='alpha',
            tag='candidate/ios/v1.2.0.201-alpha', source=SOURCE, run_id='3701', attempt='1',
            asc_max=0, public_refs=[], groups='Alpha Internal', line_name='main',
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

    def test_tag_push_without_the_original_source_is_rejected(self):
        with self.assertRaises(ValueError):
            tag.classify_cloud(self.state(event='workflow_dispatch', ref='refs/heads/main'))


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
