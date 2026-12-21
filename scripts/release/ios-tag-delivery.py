#!/usr/bin/env python3
"""Decisions for an Admin candidate tag that delivers itself."""
from datetime import datetime, timezone, timedelta
import hashlib
import ios_manual_delivery as recovery
import json
import os
from pathlib import Path
import re
import subprocess
import sys

from product_delivery import LEGACY_RECORD_REFS, RECORD_REFS, allocation, canonical

NEW_TAG = re.compile(
    r'^refs/tags/(candidate/ios/v(0|[1-9][0-9]{0,9})\.(0|[1-9][0-9]{0,9})\.(0|[1-9][0-9]{0,9})\.([1-9][0-9]{0,9})-(alpha|beta|release))$'
)
OLD_TAG = re.compile(
    r'^refs/tags/(candidate/ios/([0-9]{1,10}\.[0-9]{1,10}(?:\.[0-9]{1,10})?)-(alpha|beta|release)\.([1-9][0-9]{0,9}))$'
)
LINE_NAME = re.compile(r'^releases/ios/(0|[1-9][0-9]{0,9})\.(0|[1-9][0-9]{0,9})$')
PROJECT_ROOT = Path(__file__).resolve().parents[2]
CHANNELS = ('alpha', 'beta', 'release')
GROUP_ENV = {
    'alpha': 'AEGIS_IOS_TAG_ALPHA_GROUPS',
    'beta': 'AEGIS_IOS_TAG_BETA_GROUPS',
    'release': 'AEGIS_IOS_TAG_RELEASE_GROUPS',
}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def parse_candidate(ref):
    """Return kind 'new', 'old', or raise for a v-prefixed tag that is not exact."""
    require(isinstance(ref, str) and len(ref) < 130, 'Invalid candidate tag')
    new = NEW_TAG.fullmatch(ref)
    if new:
        tag, major, minor, patch, build, channel = new.groups()
        return {
            'kind': 'new', 'tag': tag, 'version': f'{major}.{minor}.{patch}',
            'build': build, 'channel': channel,
            'parts': (int(major), int(minor), int(patch)), 'n': int(build),
        }
    if ref.startswith('refs/tags/candidate/ios/v'):
        raise ValueError('Invalid exact iOS candidate tag')
    old = OLD_TAG.fullmatch(ref)
    if old:
        tag, version, channel, build = old.groups()
        return {'kind': 'old', 'tag': tag, 'version': version, 'build': build, 'channel': channel}
    raise ValueError('Invalid exact iOS candidate tag')


def enabled_channels(raw):
    if raw is None:
        return set()
    require(isinstance(raw, str) and len(raw) <= 100 and '\n' not in raw and '\r' not in raw,
            'Invalid tag delivery channel switch')
    if not raw.strip():
        return set()
    items = [item.strip() for item in raw.split(',')]
    require(items and all(item in CHANNELS for item in items) and len(items) == len(set(items)),
            'Invalid tag delivery channel switch')
    return set(items)


def groups_for(channel, environment):
    raw = environment.get(GROUP_ENV[channel], '')
    require(isinstance(raw, str), 'Tag delivery groups are invalid')
    groups = [item.strip() for item in raw.split(',')]
    require(1 <= len(groups) <= 100 and len(groups) == len(set(groups)), 'Tag delivery groups are invalid')
    require(all(1 <= len(group) <= 100 and not any(ord(char) < 32 or ord(char) == 127 for char in group) for group in groups),
            'Tag delivery groups are invalid')
    return ','.join(groups)


def require_project_identity(version, build):
    check = subprocess.run(
        ['ruby', str(Path(__file__).with_name('ios-project-version.rb')), str(PROJECT_ROOT), version, build],
        capture_output=True, text=True, timeout=15)
    require(check.returncode == 0, 'iOS version and build must match apps/ios/project.yml')


def admit_push(parsed, environment):
    require(parsed['kind'] == 'new', 'Old candidate tags stay on the draft path')
    channels = enabled_channels(environment.get('AEGIS_IOS_TAG_DELIVERY_CHANNELS', ''))
    require(parsed['channel'] in channels, 'Tag delivery channel is not enabled')
    require_project_identity(parsed['version'], parsed['build'])
    return {'groups': groups_for(parsed['channel'], environment)}


def maintenance_lines(lines):
    found = []
    for line in lines:
        match = LINE_NAME.fullmatch(line.get('name', ''))
        if match and line.get('ref') == 'refs/heads/' + line['name']:
            found.append((int(match.group(1)), int(match.group(2)), line['name']))
    return found


def require_line_version(line_name, version, channel, lines):
    names = {line.get('name') for line in lines}
    require(line_name in names, 'Release line is not admitted')
    parts = tuple(int(item) for item in version.split('.'))
    require(len(parts) == 3, 'Tag version must be three components')
    owned = maintenance_lines(lines)
    match = LINE_NAME.fullmatch(line_name)
    if match:
        require(channel in {'beta', 'release'}, 'Alpha tags are only admitted on main')
        require((parts[0], parts[1]) == (int(match.group(1)), int(match.group(2))),
                'Maintenance line tag version does not match the line')
        return
    require(line_name == 'main', 'Unsupported release line')
    require((parts[0], parts[1]) not in {(major, minor) for major, minor, _name in owned},
            'Main cannot publish a version owned by a maintenance line')


def version_tuple(version):
    parts = tuple(int(item) for item in version.split('.'))
    return parts if len(parts) == 3 else (*parts, 0)


def release_identity(ref):
    if ref.startswith('refs/tags/ios/'):
        ref = ref.replace('refs/tags/ios/', 'refs/tags/candidate/ios/', 1)
    try:
        return parse_candidate(ref)
    except ValueError:
        return None


def highest_public_release(refs):
    versions = (version_tuple(parsed['version']) for ref in refs if ref.startswith('refs/tags/ios/')
                and (parsed := release_identity(ref)) and parsed['channel'] == 'release')
    return max(versions, default=None)


def require_release_progression(channel, version, refs):
    if channel != 'release':
        return
    floor = highest_public_release(refs)
    require(floor is None or version_tuple(version) >= floor, 'Release version is below the newest public release')


def high_water_key(application, version):
    normalized = '.'.join(map(str, version_tuple(version)))
    return hashlib.sha256(canonical([application, 'IOS', normalized, 'build-high-water']).encode()).hexdigest()


def previous_claim(store, train, refs, *, owner=None):
    # Each new claim appends to the previous number. Competing jobs must create the same ref.
    prefixes = [f'refs/{root}build-high-water/{train}/' for root in (RECORD_REFS, LEGACY_RECORD_REFS)]
    predecessors = [ref[len(prefix):] for prefix in prefixes for ref in refs if ref.startswith(prefix)]
    if not predecessors:
        return 0
    require(all(re.fullmatch(r'0|[1-9][0-9]{0,9}', item) for item in predecessors), 'Invalid high-water ref')
    latest = max(predecessors, key=int)
    row = store.read('build-high-water', f'{train}/{latest}')
    require(row and row.get('previous') == latest and re.fullmatch(r'[1-9][0-9]{0,9}', row.get('n', ''))
            and int(row['n']) > int(latest), 'Invalid high-water record')
    if owner is not None and row['n'] == owner[0]:
        require(str(row['runId']) == owner[1], 'High-water belongs to a different producer')
    return int(row['n'])


def dispatch_triggering_ref(env):
    operation = env['RELEASE_OPERATION']
    event = env['GITHUB_EVENT_NAME']
    legacy = event == 'push' and operation == 'package' and env['GITHUB_REF'] == 'refs/tags/' + env['RELEASE_TAG']
    require(legacy or (event == 'workflow_dispatch' and operation in {'package', 'package-upload', 'upload'}),
            'Invalid dispatch allocation')
    if legacy:
        return env['GITHUB_REF']
    if operation == 'package' and env.get('RELEASE_DESTINATION') == 'github-draft':
        profile = env.get('RELEASE_PROFILE', '')
        expected = f"candidate/ios/{env['RELEASE_VERSION']}-{profile}.{env['RELEASE_BUILD']}"
        require(bool(profile) and env.get('RELEASE_TAG') == expected,
                'Only the exact legacy Draft trigger may exclude itself')
        return 'refs/tags/' + expected
    return None


def claim_dispatch(store, version, build, refs, asc_max, run_id, *, triggering_ref=None, imported=False):
    # Keep the dispatch export schema and host binding owned by the existing producer.
    train = high_water_key(store.application, version)
    previous = previous_claim(store, train, refs, owner=(build, run_id) if imported else None)
    key = allocation(store.application, version, build)
    if triggering_ref:
        parsed = parse_candidate(triggering_ref)
        require(parsed['kind'] == 'old' and triggering_ref in refs and (parsed['version'], parsed['build']) == (version, build),
                'Only the exact legacy Draft trigger may exclude itself')
    historical = historical_build_max(refs, version, triggering_ref)
    if imported:
        # The imported package can already own N and its Xcode reservation. Never advance backwards.
        require(int(build) >= max(previous, historical, int(asc_max)), 'Imported build below shared high-water')
        if previous == int(build):
            return
    else:
        require(int(build) > max(previous, historical, int(asc_max)), 'Dispatch build is not above the high-water for this version')
        require(all(store.read(kind, key) is None for kind in
                    ('export-start', 'package', 'upload-start', 'upload-result', 'tag-delivery', 'tag-retired')),
                'Build already has durable delivery state')
        require_project_identity(version, build)
    store.create('build-high-water', f'{train}/{previous}',
                 dict(previous=str(previous), n=build, runId=run_id))


def claim_build(store, *, application, version, build, channel, tag, source, run_id, attempt,
                asc_max, public_refs, groups, line_name, lines, signing='cloud', tag_object=None, actor=None, external_groups=''):
    """Occupy N only after every supplied gate has passed. A rejection writes nothing."""
    require_first_attempt('package-upload', attempt)
    parsed = parse_candidate('refs/tags/' + tag)
    require(parsed['kind'] == 'new' and (version, build, channel) == (parsed['version'], parsed['build'], parsed['channel'])
            and signing in {'manual', 'cloud'}, 'Candidate allocation identity differs')
    require_line_version(line_name, version, channel, lines)
    require_release_progression(channel, version, public_refs)
    number = int(build)
    train = high_water_key(application, version)
    previous = previous_claim(store, train, public_refs)
    historical = historical_build_max(public_refs, version, 'refs/tags/' + tag)
    require(number > max(previous, historical, int(asc_max)), 'Build is not above the high-water for this version')
    key = allocation(application, version, build)
    require(store.read('export-start', key) is None, 'Allocation already recorded; reconcile instead of replaying')
    require(store.read('tag-delivery', key) is None, 'Allocation already recorded; reconcile instead of replaying')
    require(all(store.read(kind, key) is None for kind in ('package', 'upload-start', 'upload-result', 'tag-retired')),
            'Build already has durable delivery state')
    export_payload = {'source': source, 'profile': channel, 'run_id': str(run_id), 'attempt': str(attempt)}
    tag_payload = {
        'tag': tag, 'channel': channel, 'version': version, 'build': str(number),
        'sourceSha': source['sha'], 'sourceTree': source['tree'], 'groups': groups,
        'runId': str(run_id), 'attempt': str(attempt), 'status': 'claimed',
        'line': line_name, 'signingMode': signing, 'tagObject': tag_object, 'actor': actor,
    }
    if channel == 'beta' and external_groups:
        tag_payload['externalGroups'] = groups_for('beta', {GROUP_ENV['beta']: external_groups})
    water_payload = {'n': str(number), 'previous': str(previous), 'runId': str(run_id)}
    store.create('build-high-water', f'{train}/{previous}', water_payload)
    # The enrolled Mac writes the richer manual export-start with host and signing proof.
    if signing == 'manual' and line_name == 'main':
        export_payload = None
    else:
        store.create('export-start', key, export_payload)
    store.create('tag-delivery', key, tag_payload)
    return {'allocation': key, 'export': export_payload, 'tag': tag_payload, 'highWater': water_payload}


def require_first_attempt(operation, attempt):
    require(operation not in {'package-upload', 'recover-delivery'} or str(attempt) == '1',
            'New package upload cannot be rerun; reconcile the original run before selecting a new build')


def attach_cloud_recovery(values, store, application):
    key = allocation(application, values['version'], values['build'])
    export = store.read('export-start', key) or {}
    if export.get('schema'):
        return False
    tag = store.read('tag-delivery', key)
    if not tag:
        return False
    require(tag.get('status') != 'retired' and store.read('tag-retired', key) is None,
            'Retired tag delivery cannot be recovered')
    require(tag.get('runId') == values.get('original_run_id'), 'Recovery run does not match the tag delivery')
    require(tag.get('version') == values['version'] and tag.get('build') == values['build'],
            'Recovery version differs from the tag delivery')
    require(re.fullmatch('[0-9a-f]{40}', tag.get('tagObject') or '') and tag.get('signingMode') == 'cloud' and tag.get('attempt') == '1'
            and tag.get('tag') == f"candidate/ios/v{values['version']}.{values['build']}-{tag['channel']}"
            and export == dict(source=dict(sha=tag['sourceSha'], tree=tag['sourceTree']), profile=tag['channel'],
                               run_id=tag['runId'], attempt='1'), 'Invalid original cloud allocation')
    values.update(profile=tag['channel'], recovery_kind='tag-cloud', recoverable='false', signing_mode='cloud',
                  recovery_route='classify', private_alpha='false', alpha_presets='false',
                  private_beta='false', external_beta='false', tag=tag.get('tag', ''),
                  tag_object=tag['tagObject'], tag_groups=tag.get('groups', ''), tag_delivery='false')
    return True


def retire(store, application, version, build, reason, run_id):
    key = allocation(application, version, build)
    current = store.read('tag-delivery', key)
    require(current is not None and current.get('status') != 'retired', 'Tag delivery cannot be retired twice')
    return store.create('tag-retired', key, {'retireReason': reason, 'retireRunId': str(run_id)})


def remote_tag_refs():
    refs = []
    for prefix in ('tags', LEGACY_RECORD_REFS + 'build-high-water/'):
        result = subprocess.run(
            ['gh', 'api', '--paginate', '--jq', '.[].ref', 'repos/gcsagroup/aegis-browser/git/matching-refs/' + prefix],
            capture_output=True, text=True, timeout=60)
        require(result.returncode == 0, 'Cannot read existing delivery refs')
        refs.extend(result.stdout.splitlines())
    return refs


def historical_build_max(refs, version, triggering_ref):
    train = version_tuple(version)
    builds = (int(parsed['build']) for ref in refs if ref != triggering_ref and (parsed := release_identity(ref))
              and version_tuple(parsed['version']) == train)
    return max(builds, default=0)


def cloud_origin(store, env):
    version, build = env['RELEASE_VERSION'], env['RELEASE_BUILD']
    key = allocation(store.application, version, build)
    original = env['PACKAGE_RUN_ID']
    values = dict(version=version, build=build, original_run_id=original)
    require(attach_cloud_recovery(values, store, store.application), 'Missing original cloud allocation')
    tag = store.read('tag-delivery', key)
    require(env['GITHUB_EVENT_NAME'] == 'workflow_dispatch' and env['GITHUB_RUN_ATTEMPT'] == '1'
            and env['GITHUB_REF'] == 'refs/heads/' + tag['line'] and values['tag'] == env['RELEASE_TAG']
            and env['RELEASE_PROFILE'] == values['profile'], 'Recovery dispatch differs from original line or tag')
    lines = json.loads((PROJECT_ROOT/'scripts/ci/ios-release-lines.json').read_text())['lines']
    require_line_version(tag['line'], version, tag['channel'], lines)
    run = store.api.request('actions/runs/' + original)
    require(run.get('id') == int(original) and run.get('run_attempt') == 1 and run.get('status') == 'completed'
            and run.get('event') == 'push' and run.get('head_branch') == tag['tag']
            and run.get('path') == '.github/workflows/ios-delivery.yml' and run.get('head_sha') == tag['sourceSha']
            and all(run.get(k, {}).get('id') == store.repository_id for k in ('repository', 'head_repository')),
            'Invalid original push run')
    package = store.read('package', key)
    if package is not None:
        origin = package['origin']
        require(origin == dict(repository='gcsagroup/aegis-browser', runId=int(original), attempt=1,
                               runIdLocal=f'ios-gh-{original}-1', sourceSha=tag['sourceSha'], sourceTree=tag['sourceTree'],
                               manifestSha256=origin['manifestSha256'])
                and re.fullmatch('[0-9a-f]{64}', origin['manifestSha256'])
                and package['artifact_name'] == f'ios-package-{original}-1'
                and re.fullmatch('sha256:[0-9a-f]{64}', package['artifact_digest'])
                and (package['version'], package['build'], package['profile']) == (version, build, tag['channel'])
                and re.fullmatch('[0-9a-f]{64}', package['ipa']['sha256'])
                and re.fullmatch('[0-9a-f]{32}', package['ipaMd5'])
                and package['signingMode'] == 'cloud', 'Sealed package does not match original push')
    return key, tag, package, run


class ArtifactLost(ValueError):
    """Definitive evidence only. Transport and malformed responses must propagate."""


def verify_cloud_source(store, tag, package, run, env):
    require(tag['channel'] in enabled_channels(env.get('AEGIS_IOS_TAG_DELIVERY_CHANNELS')),
            'Tag delivery channel is disabled')
    require(env['GITHUB_SHA'] == tag['sourceSha']
            and store.api.request('git/ref/heads/' + tag['line'])['object']['sha'] == tag['sourceSha']
            and env['RELEASE_TAG_OBJECT'] == tag['tagObject']
            and store.api.request('git/ref/tags/' + tag['tag'])['object']['sha'] == tag['tagObject'],
            'Original tag or release line moved')
    deadline = min(datetime.fromisoformat(run['created_at'].replace('Z', '+00:00')) + timedelta(days=30),
                   datetime.fromisoformat(package['artifactExpiresAt'].replace('Z', '+00:00')))
    if datetime.now(timezone.utc) >= deadline:
        raise ArtifactLost('Original package recovery period expired')
    row = store.api.request('actions/artifacts/' + str(package['artifact_id']), missing=True)
    if row is None:
        # Confirm a 404 against a complete, readable inventory (permissions can mask resources).
        inventory = store.api.request(f"actions/runs/{run['id']}/artifacts?per_page=100")
        rows = inventory['artifacts']
        require(len(rows) == inventory['total_count'] and all(item['id'] != package['artifact_id'] for item in rows),
                'Original artifact availability is ambiguous')
        raise ArtifactLost('Original artifact missing')
    require(row.get('id') == package['artifact_id'] and row.get('name') == package['artifact_name']
            and row.get('workflow_run', {}).get('id') == run['id'], 'Original immutable artifact identity differs')
    if row.get('expired') is True:
        raise ArtifactLost('Original artifact expired')
    require(row.get('expired') is False and re.fullmatch('sha256:[0-9a-f]{64}', row.get('digest') or ''),
            'Incomplete immutable artifact metadata')
    if row['digest'] != package['artifact_digest']:
        raise ArtifactLost('Original immutable artifact digest differs')


def verify_upload(tag, package, intent, terminal, application, *, parameters=None):
    require(package and intent == dict(operation='apple-upload', platform='ios', applicationId='com.gcsa.aegis',
            format='ipa', version=tag['version'], build=tag['build'], profile=tag['channel'],
            manifestSha256=package['origin']['manifestSha256'], parameters=parameters or {}), 'Invalid tag upload intent')
    if terminal is not None:
        result = terminal.get('result', {})
        require(terminal.get('intent') == intent and terminal.get('durableRecordSchema') == 'ios-product-delivery-v1'
                and result.get('status') == 'uploaded_processing_unverified' and result.get('appId') == application
                and result.get('reviewSubmitted') is False and terminal.get('completedAt'),
                'Upload result has no matching intent')
        if 'reconciledBy' in terminal:
            require(result.get('buildId') and result.get('uploadId'), 'Incomplete reconciled terminal')


def observe_absence(store, key, env, intent, apple):
    current = dict(runId=env['GITHUB_RUN_ID'], observedAt=apple['observedAt'], intent=intent)
    first = store.read('tag-absence', key)
    if first is None:
        store.create('tag-absence', key, current)
        return 'recheck'
    require(first['intent'] == intent and first['runId'] != current['runId'], 'Independent recovery GET required')
    times = [datetime.fromisoformat(row['observedAt'].replace('Z', '+00:00')) for row in (first, current)]
    if times[1] - times[0] < timedelta(minutes=60):
        return 'recheck'
    require(store.read('upload-result', key) is None and recovery.recent_apple_absence(apple),
            'Recheck the upload outcome before retirement')
    store.create('tag-retired', key, dict(retireReason='C3', retireRunId=current['runId'], observations=[first, current]))
    return 'retire'


def recover_cloud(store, env, apple):
    key, tag, package, run = cloud_origin(store, env)
    require(apple.get('version') == tag['version'] and apple.get('build') == tag['build']
            and apple.get('appId') == store.application and not apple.get('waitReadIncomplete')
            and isinstance(apple.get('uploads'), list) and apple.get('observedAt'), 'Incomplete Apple inventory')
    observed = datetime.fromisoformat(apple['observedAt'].replace('Z', '+00:00'))
    require(-120 <= (datetime.now(timezone.utc) - observed).total_seconds() <= 900, 'Stale Apple inventory')
    intent = store.read('upload-start', key)
    result = store.read('upload-result', key)
    if intent is not None or result is not None:
        verify_upload(tag, package, intent, result, store.application)
        if result is not None:
            return 'status'
        if recovery.recent_apple_absence(apple):
            return observe_absence(store, key, env, intent, apple)
        audience = 'INTERNAL_ONLY' if tag['channel'] == 'alpha' else 'APP_STORE_ELIGIBLE'
        report = recovery.reconcile(apple, package, intent, None, audience, ipa_md5=package['ipaMd5'])
        require(report.get('appleUploadId') and apple.get('buildId') and len(apple['uploads']) == 1
                and apple['uploads'][0]['state'] == 'COMPLETE' and apple['buildAudienceType'] == audience,
                'C3 upload outcome unverified. Recheck after 60 minutes. Never resend.')
        terminal = dict(intent=intent, durableRecordSchema='ios-product-delivery-v1',
                        completedAt=datetime.now(timezone.utc).isoformat(), reconciledBy=env['GITHUB_RUN_ID'],
                        result=dict(status='uploaded_processing_unverified', appId=apple['appId'],
                                    reviewSubmitted=False, buildId=apple['buildId'], uploadId=report['appleUploadId']))
        store.create('upload-result', key, terminal)
        return 'reconcile'
    absent = recovery.recent_apple_absence(apple)
    proof = package and package.get('cloudReservation')
    if not absent:
        require(proof and apple.get('verifiedReservation') == proof and apple['buildId'] is None
                and apple['processingState'] == 'NOT_FOUND' and len(apple['uploads']) == 1
                and apple['uploads'][0]['state'] == 'AWAITING_UPLOAD'
                and [apple['uploads'][0]['id']] == [item['id'] for item in proof['reservations']],
                'Apple build or pending upload blocks cloud recovery')
    if package and tag['sourceSha'] == env['GITHUB_SHA']:
        try:
            verify_cloud_source(store, tag, package, run, env)
        except ArtifactLost:
            pass
        else:
            require(proof and (not absent or proof['reservations'] == []), 'Sealed reservation changed or missing')
            return 'upload'
    require(absent and store.read('upload-start', key) is None, 'Retirement requires Apple absence and no intent')
    retire(store, store.application, tag['version'], tag['build'], 'C1' if package is None else 'C2x', env['GITHUB_RUN_ID'])
    return 'retire'


def uploaded_receipt(store, env):
    import importlib.util
    spec = importlib.util.spec_from_file_location('receipt', Path(__file__).with_name('ios-delivery-receipt.py'))
    codec = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(codec)
    key, tag, package, run = cloud_origin(store, env)
    terminal = store.read('upload-result', key)
    require(terminal, 'Missing durable upload result')
    verify_upload(tag, package, store.read('upload-start', key), terminal, store.application)
    return codec.encode(tag['channel'], tag['version'], tag['build'], run['id'], run['id'], 1,
                        package['origin']['manifestSha256'], uploaded=True)


def main():
    command = sys_argv()
    if command == 'admit-line':
        payload = json.loads(Path(os.environ['IOS_ADMISSION_JSON']).read_text())
        require_line_version(payload['line'], os.environ['RELEASE_VERSION'], os.environ['RELEASE_PROFILE'],
                             json.loads(Path(os.environ['IOS_RELEASE_LINES']).read_text())['lines'])
        return
    if command in {'claim', 'claim-dispatch'}:
        from product_delivery import GitHub, Records
        store = Records(GitHub('gcsagroup/aegis-browser'), 1348409663, '6827988433')
        refs = remote_tag_refs()
        if command == 'claim-dispatch':
            operation = os.environ['RELEASE_OPERATION']
            triggering_ref = dispatch_triggering_ref(os.environ)
            if operation != 'package':
                require(os.environ['GITHUB_RUN_ATTEMPT'] == '1', 'Invalid allocation attempt')
            imported = operation == 'upload'
            claim_dispatch(store, os.environ['RELEASE_VERSION'], os.environ['RELEASE_BUILD'], refs,
                           '0' if operation == 'package' else os.environ['ASC_MAX_BUILD'],
                           os.environ['PACKAGE_RUN_ID'] if imported else os.environ['GITHUB_RUN_ID'],
                           triggering_ref=triggering_ref, imported=imported)
            return
        require(os.environ['GITHUB_EVENT_NAME'] == 'push' and os.environ['GITHUB_REF'] in refs
                and os.environ['GITHUB_REF'] == 'refs/tags/' + os.environ['RELEASE_TAG'],
                'Candidate missing from tag inventory')
        source = {'sha': os.environ['GITHUB_SHA'], 'tree': os.environ['SOURCE_TREE']}
        lines = json.loads(Path('scripts/ci/ios-release-lines.json').read_text())['lines']
        signing = os.environ['RELEASE_SIGNING_MODE']
        require((os.environ['RELEASE_RECOVERABLE'] == 'true') == (signing == 'manual' and os.environ['RELEASE_LINE'] == 'main'),
                'Manual recovery enrollment does not match admitted line')
        claimed = claim_build(
            external_groups=os.environ.get('AEGIS_IOS_TAG_BETA_EXTERNAL_GROUPS', ''),
            signing=signing, tag_object=os.environ['RELEASE_TAG_OBJECT'],
            actor=dict(id=os.environ['GITHUB_ACTOR_ID'], login=os.environ['GITHUB_ACTOR']),
            store=store, application='6827988433', version=os.environ['RELEASE_VERSION'], build=os.environ['RELEASE_BUILD'],
            channel=os.environ['RELEASE_PROFILE'], tag=os.environ['RELEASE_TAG'], source=source,
            run_id=os.environ['GITHUB_RUN_ID'], attempt=os.environ['GITHUB_RUN_ATTEMPT'],
            asc_max=os.environ['ASC_MAX_BUILD'],
            public_refs=refs, groups=os.environ['TAG_GROUPS'], line_name=os.environ['RELEASE_LINE'], lines=lines,
        )
        with open(os.environ['GITHUB_STEP_SUMMARY'], 'a') as summary:
            summary.write('### Candidate allocation\n\n```json\n' + canonical(claimed) + '\n```\n')
        return
    if command in {'classify', 'reservation'}:
        from product_delivery import GitHub, Records
        store = Records(GitHub('gcsagroup/aegis-browser'), 1348409663, '6827988433')
        if command == 'reservation':
            key, _, package, _ = cloud_origin(store, os.environ)
            if package and package.get('cloudReservation') and store.read('upload-start', key) is None:
                with open(os.environ['GITHUB_OUTPUT'], 'a') as output:
                    output.write('proof=' + canonical(package['cloudReservation']) + '\n')
            return
        apple = recovery.unpack_apple(os.environ['RELEASE_RECOVERY_APPLE'], os.environ['RELEASE_VERSION'],
                                      os.environ['RELEASE_BUILD'])
        route = recover_cloud(store, os.environ, apple)
        token = uploaded_receipt(store, os.environ) if route in {'reconcile', 'status'} else None
        with open(os.environ['GITHUB_OUTPUT'], 'a') as output:
            if token:
                output.write('delivery_receipt=' + token + '\n')
            output.write('route=' + route + '\n')
            if route == 'upload':
                key = allocation(store.application, os.environ['RELEASE_VERSION'], os.environ['RELEASE_BUILD'])
                output.write('manifest=' + store.read('package', key)['origin']['manifestSha256'] + '\n')
        with open(os.environ['GITHUB_STEP_SUMMARY'], 'a') as summary:
            summary.write(f"Cloud recovery of run {os.environ['PACKAGE_RUN_ID']} → {route} (run {os.environ['GITHUB_RUN_ID']})\n")
            if token:
                summary.write(f'Full uploaded receipt (requires original artifact and source)\n\n```text\n{token}\n```\n')
            if route == 'recheck':
                summary.write('Run Recover delivery again at least 60 minutes after the first absence. Never resend.\n')
        print('Cloud recovery route:', route)
        return
    raise ValueError('Unknown tag delivery command')


def sys_argv():
    import sys
    require(len(sys.argv) == 2, 'Usage: ios-tag-delivery.py admit-line|claim|claim-dispatch|reservation|classify')
    return sys.argv[1]


if __name__ == '__main__':
    try:
        main()
    except ValueError as error:
        print(str(error), file=sys.stderr)
        raise SystemExit(1) from error
