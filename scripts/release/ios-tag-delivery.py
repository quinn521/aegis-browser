#!/usr/bin/env python3
"""Decisions for an Admin candidate tag that delivers itself."""
import hashlib
import json
import os
from pathlib import Path
import re
import sys

from product_delivery import allocation, canonical

NEW_TAG = re.compile(
    r'^refs/tags/(candidate/ios/v(0|[1-9][0-9]{0,9})\.(0|[1-9][0-9]{0,9})\.(0|[1-9][0-9]{0,9})\.([1-9][0-9]{0,9})-(alpha|beta|release))$'
)
OLD_TAG = re.compile(
    r'^refs/tags/(candidate/ios/([0-9]{1,10}\.[0-9]{1,10}(?:\.[0-9]{1,10})?)-(alpha|beta|release)\.([1-9][0-9]{0,9}))$'
)
LINE_NAME = re.compile(r'^releases/ios/(0|[1-9][0-9]{0,9})\.(0|[1-9][0-9]{0,9})$')
PUBLIC_RELEASE = re.compile(
    r'^refs/tags/ios/(0|[1-9][0-9]{0,9})\.(0|[1-9][0-9]{0,9})\.(0|[1-9][0-9]{0,9})-release\.([1-9][0-9]{0,9})$'
)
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


def marketing_version(text):
    require(isinstance(text, str), 'project.yml marketing version is missing')
    match = re.search(r'(?m)^[ \t]*MARKETING_VERSION:[ \t]*["\']?([^"\'#\n]+)["\']?[ \t]*$', text)
    require(match is not None, 'project.yml marketing version is missing')
    raw = match.group(1).strip()
    require(re.fullmatch(r'[0-9]{1,10}(?:\.[0-9]{1,10}){0,2}', raw) is not None, 'project.yml marketing version is invalid')
    parts = [str(int(item)) for item in raw.split('.')]
    return '.'.join(parts + ['0'] * (3 - len(parts)))


def groups_for(channel, environment):
    raw = environment.get(GROUP_ENV[channel], '')
    require(isinstance(raw, str), 'Tag delivery groups are invalid')
    groups = [item.strip() for item in raw.split(',') if item.strip()]
    require(1 <= len(groups) <= 100 and len(groups) == len(set(groups)), 'Tag delivery groups are invalid')
    require(all(1 <= len(group) <= 100 and not any(ord(char) < 32 or ord(char) == 127 for char in group) for group in groups),
            'Tag delivery groups are invalid')
    return ','.join(groups)


def admit_push(parsed, environment, project_text):
    require(parsed['kind'] == 'new', 'Old candidate tags stay on the draft path')
    channels = enabled_channels(environment.get('AEGIS_IOS_TAG_DELIVERY_CHANNELS', ''))
    require(parsed['channel'] in channels, 'Tag delivery channel is not enabled')
    expected = marketing_version(project_text)
    require(parsed['version'] == expected, 'Tag version differs from project.yml')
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
    return tuple(int(item) for item in version.split('.'))


def highest_public_release(refs):
    found = [version_tuple(f'{match.group(1)}.{match.group(2)}.{match.group(3)}')
             for ref in refs if (match := PUBLIC_RELEASE.fullmatch(ref))]
    return max(found) if found else None


def require_release_progression(channel, version, refs):
    if channel != 'release':
        return
    floor = highest_public_release(refs)
    require(floor is None or version_tuple(version) >= floor, 'Release version is below the newest public release')


def high_water_key(application):
    return hashlib.sha256(canonical([application, 'IOS', 'build-high-water']).encode()).hexdigest()


def claim_build(store, *, application, version, build, channel, tag, source, run_id, attempt,
                asc_max, historical_max, public_refs, groups, line_name, lines):
    """Occupy N only after every supplied gate has passed. A rejection writes nothing."""
    require_line_version(line_name, version, channel, lines)
    require_release_progression(channel, version, public_refs)
    number = int(build)
    pointer = high_water_key(application)
    current = store.read('build-high-water', pointer)
    previous = int(current['n']) if current else 0
    limit = max(previous, int(historical_max), int(asc_max))
    require(number > limit, 'Build is not above the high-water')
    key = allocation(application, version, build)
    require(store.read('export-start', key) is None, 'Allocation already recorded; reconcile instead of replaying')
    require(store.read('tag-delivery', key) is None, 'Allocation already recorded; reconcile instead of replaying')
    export_payload = {'source': source, 'profile': channel, 'run_id': str(run_id), 'attempt': str(attempt)}
    tag_payload = {
        'tag': tag, 'channel': channel, 'version': version, 'build': str(number),
        'sourceSha': source['sha'], 'sourceTree': source['tree'], 'groups': groups,
        'runId': str(run_id), 'attempt': str(attempt), 'status': 'claimed',
        'line': line_name, 'artifactExpiresAt': '',
    }
    water_payload = {'n': str(number), 'previous': str(previous), 'runId': str(run_id)}
    store.create('export-start', key, export_payload)
    store.create('tag-delivery', key, tag_payload)
    if current is None:
        store.create('build-high-water', pointer, water_payload)
    else:
        store.replace('build-high-water', pointer, water_payload, current)
    require(store.read('export-start', key) == export_payload, 'Unknown record readback; no side effect is authorized')
    require(store.read('tag-delivery', key) == tag_payload, 'Unknown record readback; no side effect is authorized')
    require(store.read('build-high-water', pointer) == water_payload, 'Unknown record readback; no side effect is authorized')
    return {'allocation': key, 'export': export_payload, 'tag': tag_payload, 'highWater': water_payload}


def require_first_attempt(operation, attempt):
    require(operation not in {'package-upload', 'recover-delivery'} or str(attempt) == '1',
            'New package upload cannot be rerun; reconcile the original run before selecting a new build')


def classify_cloud(state):
    """Return the first matching cloud recovery route. This never uploads."""
    require(state.get('manual_schema') is not True, 'Manual recovery stays on the enrolled route')
    require(state.get('event') == 'push' and isinstance(state.get('ref'), str)
            and state['ref'].startswith('refs/tags/candidate/ios/v'),
            'Cloud recovery requires the original tag push')
    if not state.get('export_start'):
        return {'state': 'C0', 'route': 'repush', 'upload': False, 'write': False}
    if not state.get('package'):
        return {'state': 'C1', 'route': 'retire', 'upload': False, 'write': False}
    if not state.get('upload_start'):
        moved = state.get('line_tip_sha') != state.get('source_sha') or state.get('head_sha') != state.get('source_sha')
        intact = (state.get('artifact_valid') is True and state.get('digest_matches') is True
                  and state.get('manifest_matches') is True and not moved)
        if intact:
            return {'state': 'C2', 'route': 'upload', 'upload': True, 'write': False}
        return {'state': 'C2x', 'route': 'retire', 'upload': False, 'write': False}
    if not state.get('upload_result'):
        if state.get('apple_present') is True and state.get('apple_checksum_matches') is True:
            return {'state': 'C3', 'route': 'reconcile', 'upload': False, 'write': True}
        if state.get('apple_present') is True:
            return {'state': 'C3', 'route': 'stop', 'upload': False, 'write': False}
        if state.get('recheck_due') is True:
            return {'state': 'C3', 'route': 'retire', 'upload': False, 'write': False}
        return {'state': 'C3', 'route': 'wait', 'upload': False, 'write': False}
    return {'state': 'C4', 'route': 'status', 'upload': False, 'write': False}


def attach_cloud_recovery(values, store, application):
    key = allocation(application, values['version'], values['build'])
    export = store.read('export-start', key) or {}
    if export.get('schema'):
        return False
    tag = store.read('tag-delivery', key)
    if not tag:
        return False
    require(tag.get('status') != 'retired', 'Retired tag delivery cannot be recovered')
    require(tag.get('runId') == values.get('original_run_id'), 'Recovery run does not match the tag delivery')
    require(tag.get('version') == values['version'] and tag.get('build') == values['build'],
            'Recovery version differs from the tag delivery')
    values.update(profile=tag['channel'], recovery_kind='tag-cloud', recoverable='false', signing_mode='cloud',
                  recovery_route='classify', private_alpha='false', alpha_presets='false',
                  private_beta='false', external_beta='false', tag=tag.get('tag', ''),
                  tag_groups=tag.get('groups', ''), tag_delivery='true')
    return True


def retire(store, application, version, build, reason, run_id):
    key = allocation(application, version, build)
    current = store.read('tag-delivery', key)
    require(current is not None and current.get('status') != 'retired', 'Tag delivery cannot be retired twice')
    updated = dict(current)
    updated['status'] = 'retired'
    updated['retireReason'] = reason
    updated['retireRunId'] = str(run_id)
    store.replace('tag-delivery', key, updated, current)
    require(store.read('tag-delivery', key)['status'] == 'retired', 'Unknown record readback; no side effect is authorized')
    return updated


def _project_text(path):
    return Path(path).read_text()


def remote_tag_refs():
    import subprocess
    result = subprocess.run(
        ['gh', 'api', '--paginate', 'repos/gcsagroup/aegis-browser/git/matching-refs/tags'],
        capture_output=True, text=True, timeout=60)
    require(result.returncode == 0 and result.stdout, 'Cannot read existing tags')
    payload = json.loads(result.stdout)
    rows = payload if isinstance(payload, list) else [payload]
    return [row['ref'] for row in rows if isinstance(row, dict) and isinstance(row.get('ref'), str)]


def historical_build_max(refs):
    numbers = []
    for ref in refs:
        try:
            parsed = parse_candidate(ref)
        except ValueError:
            parsed = None
        if parsed is not None:
            numbers.append(int(parsed['build']))
        public = PUBLIC_RELEASE.fullmatch(ref)
        if public:
            numbers.append(int(public.group(4)))
    return max(numbers) if numbers else 0


def github_json(path):
    import subprocess
    result = subprocess.run(
        ['gh', 'api', 'repos/gcsagroup/aegis-browser/' + path],
        capture_output=True, text=True, timeout=60)
    require(result.returncode == 0 and result.stdout, 'Cannot read GitHub delivery state')
    return json.loads(result.stdout)


def observed_artifact_ok(package):
    if not package or not isinstance(package.get('artifact_id'), int):
        return False
    row = github_json('actions/artifacts/' + str(package['artifact_id']))
    return row.get('expired') is False and row.get('digest') == package.get('artifact_digest')


def recovery_state(store, application, version, build, head_sha, line_tip, artifact_ok):
    key = allocation(application, version, build)
    export = store.read('export-start', key) or {}
    package = store.read('package', key)
    tag = store.read('tag-delivery', key) or {}
    source = export.get('source') if isinstance(export.get('source'), dict) else {}
    apple = os.environ.get('IOS_APPLE_PRESENT', '')
    checksum = os.environ.get('IOS_APPLE_CHECKSUM', '')
    return {
        'manual_schema': bool(export.get('schema')),
        'event': 'push',
        'ref': 'refs/tags/' + tag['tag'] if tag.get('tag') else '',
        'export_start': bool(export),
        'package': package is not None,
        'upload_start': store.read('upload-start', key) is not None,
        'upload_result': store.read('upload-result', key) is not None,
        'artifact_valid': artifact_ok,
        'digest_matches': artifact_ok,
        'manifest_matches': bool(package and package.get('origin', {}).get('manifestSha256')),
        'line_tip_sha': line_tip,
        'source_sha': source.get('sha'),
        'head_sha': head_sha,
        'apple_present': {'true': True, 'false': False}.get(apple),
        'apple_checksum_matches': {'true': True, 'false': False}.get(checksum),
        'recheck_due': os.environ.get('IOS_RECHECK_DUE') == 'true',
    }


def main():
    command = sys_argv()
    if command == 'admit-line':
        payload = json.loads(Path(os.environ['IOS_ADMISSION_JSON']).read_text())
        require_line_version(payload['line'], os.environ['RELEASE_VERSION'], os.environ['RELEASE_PROFILE'],
                             json.loads(Path(os.environ['IOS_RELEASE_LINES']).read_text())['lines'])
        return
    if command == 'claim':
        from product_delivery import GitHub, Records
        store = Records(GitHub('gcsagroup/aegis-browser'), 1348409663, '6827988433')
        refs = json.loads(os.environ['IOS_PUBLIC_REFS']) if os.environ.get('IOS_PUBLIC_REFS') else remote_tag_refs()
        historical = os.environ.get('IOS_HISTORICAL_MAX')
        source = {'sha': os.environ['GITHUB_SHA'], 'tree': os.environ['SOURCE_TREE']}
        lines = json.loads(Path('scripts/ci/ios-release-lines.json').read_text())['lines']
        claim_build(
            store, application='6827988433', version=os.environ['RELEASE_VERSION'], build=os.environ['RELEASE_BUILD'],
            channel=os.environ['RELEASE_PROFILE'], tag=os.environ['RELEASE_TAG'], source=source,
            run_id=os.environ['GITHUB_RUN_ID'], attempt=os.environ['GITHUB_RUN_ATTEMPT'],
            asc_max=os.environ['ASC_MAX_BUILD'], historical_max=historical if historical is not None else historical_build_max(refs),
            public_refs=refs, groups=os.environ['TAG_GROUPS'], line_name=os.environ['RELEASE_LINE'], lines=lines,
        )
        return
    if command == 'classify':
        from product_delivery import GitHub, Records
        store = Records(GitHub('gcsagroup/aegis-browser'), 1348409663, '6827988433')
        key = allocation('6827988433', os.environ['RELEASE_VERSION'], os.environ['RELEASE_BUILD'])
        tag = store.read('tag-delivery', key) or {}
        package = store.read('package', key)
        require(tag.get('line') and tag.get('tag'), 'Tag delivery record is missing')
        line_tip = github_json('git/ref/heads/' + tag['line'])['object']['sha']
        decision = classify_cloud(recovery_state(
            store, '6827988433', os.environ['RELEASE_VERSION'], os.environ['RELEASE_BUILD'],
            os.environ['GITHUB_SHA'], line_tip, observed_artifact_ok(package)))
        with open(os.environ['GITHUB_OUTPUT'], 'a') as output:
            output.write('route=' + decision['route'] + '\n')
            output.write('state=' + decision['state'] + '\n')
            manifest = (package or {}).get('origin', {}).get('manifestSha256', '')
            if manifest:
                output.write('manifest=' + manifest + '\n')
        if decision['route'] == 'upload':
            return
        if decision['route'] == 'retire':
            retire(store, '6827988433', os.environ['RELEASE_VERSION'], os.environ['RELEASE_BUILD'],
                   decision['state'], os.environ['GITHUB_RUN_ID'])
        return
    raise ValueError('Unknown tag delivery command')


def sys_argv():
    import sys
    require(len(sys.argv) == 2, 'Usage: ios-tag-delivery.py admit-line|claim|classify')
    return sys.argv[1]


if __name__ == '__main__':
    try:
        main()
    except ValueError as error:
        print(str(error), file=sys.stderr)
        raise SystemExit(1) from error
