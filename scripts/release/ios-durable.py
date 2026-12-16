#!/usr/bin/env python3
"""Aegis adapter for permanent allocation, package and upload records."""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess

from product_delivery import GitHub, Records, allocation

REPOSITORY = 'gcsagroup/aegis-browser'
REPOSITORY_ID = 1348409663
APPLICATION = '6827988433'


def records():
    return Records(GitHub(REPOSITORY), REPOSITORY_ID, APPLICATION)


def key(version, build):
    return allocation(APPLICATION, version, build)


def source():
    return {name: subprocess.check_output(['git', 'rev-parse', ref], text=True).strip()
            for name, ref in [('sha', 'HEAD'), ('tree', 'HEAD^{tree}')]}


def jobs(api, run_id, attempt):
    result = []
    for page in range(1, 101):
        rows = api.request(f'actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100&page={page}')
        result.extend(rows['jobs'])
        if len(rows['jobs']) < 100:
            if len(result) != rows['total_count']:
                raise ValueError('Incomplete job inventory')
            return result
    raise ValueError('Job inventory exceeds limit')


def producer(api, run_id, attempt, sha):
    run = api.request(f'actions/runs/{run_id}/attempts/{attempt}')
    if (run['id'] != run_id or run['run_attempt'] != attempt or run['head_sha'] != sha
            or run['repository']['id'] != REPOSITORY_ID or run['head_repository']['id'] != REPOSITORY_ID
            or run['path'] not in {'.github/workflows/ios-delivery.yml', '.github/workflows/ios-delivery-full.yml'}
            or run['event'] not in {'workflow_dispatch', 'push'}):
        raise ValueError('Package producer run differs')
    matches = [row for row in jobs(api, run_id, attempt)
               if row['name'] == 'ios-package' or row['name'].endswith(' / ios-package')]
    if (len(matches) != 1 or matches[0]['status'] != 'completed' or matches[0]['conclusion'] != 'success'
            or matches[0]['head_sha'] != sha or matches[0]['run_id'] != run_id
            or matches[0]['run_attempt'] != attempt or type(matches[0]['id']) is not int):
        raise ValueError('Original package job was not successful')
    return matches[0]


def _positive_id(value):
    return isinstance(value, str) and re.fullmatch(r'[1-9][0-9]*', value) is not None


def tag_producer(claim, start=None, recovered=None):
    """Return validated (run_id, attempt, is_recovery) for a claimed tag delivery."""
    if (not isinstance(claim, dict) or claim.get('status') != 'claimed'
            or claim.get('signingMode') not in {'manual', 'cloud'}
            or not _positive_id(claim.get('runId')) or claim.get('attempt') != '1'
            or not all(isinstance(claim.get(k), str) and claim[k]
                       for k in ('tag', 'version', 'build', 'channel', 'line', 'sourceSha', 'sourceTree'))
            or claim['tag'] != f"candidate/ios/v{claim['version']}.{claim['build']}-{claim['channel']}"):
        raise ValueError('Tag claim is invalid')
    if recovered is None:
        return claim['runId'], '1', False
    from ios_manual_delivery import SCHEMA
    claim_source = {'sha': claim['sourceSha'], 'tree': claim['sourceTree']}
    if (claim['signingMode'] != 'manual' or claim['line'] != 'main'
            or not isinstance(start, dict) or not isinstance(recovered, dict)
            or start.get('schema') != SCHEMA or start.get('kind') != 'standard'
            or start.get('run_id') != claim['runId'] or start.get('attempt') != '1'
            or start.get('version') != claim['version'] or start.get('build') != claim['build']
            or start.get('profile') != claim['channel'] or start.get('source') != claim_source
            or recovered.get('schema') != SCHEMA or recovered.get('kind') != 'standard'
            or recovered.get('original_run') != claim['runId']
            or not _positive_id(recovered.get('run_id')) or recovered.get('attempt') != '1'
            or recovered['run_id'] == claim['runId']
            or recovered.get('profile') != claim['channel'] or recovered.get('source') != claim_source
            or start.get('input_sha256') is not None or recovered.get('input_sha256') is not None
            or any(not isinstance(start.get(k), str) or not start[k] or recovered.get(k) != start[k]
                   for k in ('runner', 'host_sha256', 'signing_sha256', 'archive_settings_sha256',
                             'version', 'build'))):
        raise ValueError('Tag recovery producer chain is invalid')
    return recovered['run_id'], '1', True


def valid_tag_run(claim, run, run_id, attempt, *, recovered=False, sha=None):
    """Return True when run matches the expected GitHub workflow run for claim."""
    if not isinstance(claim, dict) or not isinstance(run, dict):
        return False
    expected_sha = claim.get('sourceSha') if sha is None else sha
    if (not _positive_id(run_id) or not _positive_id(attempt)
            or not isinstance(expected_sha, str) or not expected_sha
            or type(run.get('id')) is not int or run['id'] != int(run_id)
            or type(run.get('run_attempt')) is not int or run['run_attempt'] != int(attempt)
            or run.get('head_sha') != expected_sha
            or run.get('status') != 'completed'
            or run.get('path') != '.github/workflows/ios-delivery.yml'
            or any(not isinstance(run.get(k), dict) or run[k].get('id') != REPOSITORY_ID
                   for k in ('repository', 'head_repository'))):
        return False
    if not recovered:
        return (run_id == claim.get('runId') and attempt == '1'
                and run.get('event') == 'push'
                and isinstance(claim.get('tag'), str) and bool(claim['tag'])
                and run.get('head_branch') == claim['tag'])
    from ios_manual_delivery import RECOVERY
    version, build = claim.get('version'), claim.get('build')
    return (claim.get('signingMode') == 'manual' and claim.get('line') == 'main'
            and claim.get('sourceSha') == expected_sha and run_id != claim.get('runId')
            and attempt == '1'
            and isinstance(version, str) and bool(version)
            and isinstance(build, str) and bool(build)
            and run.get('event') == 'workflow_dispatch'
            and run.get('head_branch') == 'main'
            and run.get('display_title') == f'iOS Delivery {RECOVERY} {version}({build})')


def seal(directory, environment):
    manifest = json.loads((directory / 'ios-manifest.json').read_text())
    origin = json.loads((directory / 'package-origin.json').read_text())
    spec = importlib.util.spec_from_file_location('seal_transport', Path(__file__).with_name('artifact-transport.py'))
    transport = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(transport)
    transport.verify_package(directory, origin['sourceSha'], origin['sourceTree'], origin['manifestSha256'])
    if (origin.get('repository') != REPOSITORY or
            source() != dict(sha=origin['sourceSha'], tree=origin['sourceTree'])):
        raise ValueError('Sealing source differs from the exact package source')
    store = records()
    original = producer(store.api, origin['runId'], origin['attempt'], origin['sourceSha'])
    artifacts = store.api.request(f"actions/runs/{origin['runId']}/artifacts?per_page=100")
    names = {f"ios-delivery-{origin['runId']}-{origin['attempt']}",
             f"ios-package-{origin['runId']}-{origin['attempt']}"}
    rows = [row for row in artifacts['artifacts'] if row['name'] in names and not row['expired']]
    if (artifacts['total_count'] > 100 or len(rows) != 1
            or type(rows[0].get('id')) is not int or rows[0]['id'] <= 0
            or re.fullmatch(r'sha256:[0-9a-f]{64}', rows[0].get('digest', '')) is None):
        raise ValueError('Exact immutable package artifact unavailable')
    payload = dict(origin=origin, package_job_id=original['id'], artifact_id=rows[0]['id'],
                   artifact_digest=rows[0]['digest'], artifact_name=rows[0]['name'],
                   version=manifest['version'], build=manifest['build'], profile=manifest['profile'])
    budget = key(manifest['version'], manifest['build'])
    if environment.get('GITHUB_ACTIONS') == 'true':
        expected = {'version': environment['RELEASE_VERSION'], 'build': environment['RELEASE_BUILD'],
                    'profile': environment['RELEASE_PROFILE']}
        if (any(manifest[name] != value for name, value in expected.items())
                or origin['runId'] != int(environment['GITHUB_RUN_ID'])
                or origin['attempt'] != int(environment['GITHUB_RUN_ATTEMPT'])
                or origin['manifestSha256'] != environment['RELEASE_MANIFEST_SHA256']):
            raise ValueError('Sealing request differs from this workflow allocation')
    from ios_manual_delivery import SCHEMA, seal_key
    export_start = store.read('export-start', budget)
    start = export_start
    recovered = None
    manual_enrolled = start is not None and start.get('schema') == SCHEMA
    if manual_enrolled:
        recovered = store.read('archive-recovery', budget)
        owner = recovered or start
        manual = store.read('manual-sealed', seal_key(budget, owner['run_id'], owner['attempt']))
        if (owner.get('kind') != 'standard' or manual is None or manual.get('archive') != owner
                or manual.get('manifestSha256') != origin['manifestSha256']):
            raise ValueError('Public artifact differs from the original manual delivery seal')
        start = owner
    if (start is None or start['source'] != dict(sha=origin['sourceSha'], tree=origin['sourceTree'])
            or start['profile'] != manifest['profile'] or start['run_id'] != str(origin['runId'])
            or start['attempt'] != str(origin['attempt'])):
        raise ValueError('Package has no matching export allocation')
    candidate = (environment.get('GITHUB_EVENT_NAME') == 'push'
                 and (environment.get('RELEASE_TAG') or '').startswith('candidate/ios/v'))
    tag = store.read('tag-delivery', budget)
    if candidate or tag is not None:
        if not manual_enrolled:
            recovered = store.read('archive-recovery', budget)
        try:
            producer_run, producer_attempt, is_recovery = tag_producer(tag, export_start, recovered)
        except ValueError as error:
            raise ValueError('Package seal differs from the tag claim') from error
        details = manifest.get('details')
        signing_mode = details.get('signingMode') if isinstance(details, dict) else None
        if ((tag['version'], tag['build'], tag['channel']) != (manifest['version'], manifest['build'], manifest['profile'])
                or (tag['sourceSha'], tag['sourceTree']) != (origin['sourceSha'], origin['sourceTree'])
                or type(origin.get('runId')) is not int or type(origin.get('attempt')) is not int
                or str(origin['runId']) != producer_run or str(origin['attempt']) != producer_attempt
                or signing_mode != tag['signingMode']
                or (is_recovery and (not manual_enrolled or environment.get('GITHUB_EVENT_NAME') != 'workflow_dispatch'))
                or (not is_recovery and (not candidate or environment['RELEASE_TAG'] != tag['tag']))):
            raise ValueError('Package seal differs from the tag claim')
        ipa = next(asset for asset in manifest['assets'] if asset['name'].endswith('.ipa'))
        with (directory / ipa['name']).open('rb') as content:
            md5 = hashlib.file_digest(content, lambda: hashlib.md5(usedforsecurity=False)).hexdigest()
        payload.update(ipa=ipa, ipaMd5=md5, signingMode=tag['signingMode'], artifactExpiresAt=rows[0]['expires_at'])
        if tag['signingMode'] == 'cloud':
            if manifest['details'].get('cloudReservation') != 'cloud-upload-reservation.json':
                raise ValueError('Missing manifest-bound cloud reservation')
            proof = json.loads((directory / 'cloud-upload-reservation.json').read_text())
            if (proof.get('source') != start['source'] or proof.get('version') != manifest['version']
                    or proof.get('build') != manifest['build'] or proof.get('absentBeforeExport') is not True
                    or not isinstance(proof.get('reservations'), list) or len(proof['reservations']) > 1):
                raise ValueError('Cloud reservation differs from sealed source')
            payload['cloudReservation'] = proof
        if environment.get('GITHUB_STEP_SUMMARY'):
            with open(environment['GITHUB_STEP_SUMMARY'], 'a') as summary:
                summary.write(f"Package {rows[0]['id']} expires {rows[0]['expires_at']}. Keep the release line unchanged until recovery completes.\n")
    store.create('package', budget, payload)


def private_upload_snapshot(path, delivery, sealed, recovery):
    if path is None:
        raise ValueError('Enrolled upload result requires the private uploaded IPA snapshot')
    runner_temp = recovery.private(Path(os.environ['RUNNER_TEMP']).resolve(strict=True), confined=True)
    name = f'Aegis-{delivery.profile}-{delivery.version}-{delivery.build}-ios.ipa'
    prefix = f"aegis-ios-asc-{os.environ['RELEASE_RUN_ID']}-"
    if (runner_temp.stat().st_mode & 0o022 or path.parent.parent != runner_temp
            or re.fullmatch(re.escape(prefix) + r'[a-z0-9_-]+', path.parent.name) is None
            or path.name != name or sealed['ipa']['name'] != name):
        raise ValueError("Uploaded IPA must be the formal snapshot in this job's private temporary directory")
    recovery.private(path.parent)
    snapshot = recovery.private(path, file=True)
    if snapshot.stat().st_nlink != 1:
        raise ValueError('Uploaded IPA snapshot must be a private copy')
    return snapshot


def manual_delivery_writer(store, budget, directory, intent, *, operation, uploaded_ipa, action=None):
    from ios_manual_delivery import SCHEMA, RECOVERY, PRIMARY
    enrolled = (store.read('export-start', budget) or {}).get('schema') == SCHEMA
    enabled = os.environ.get('RELEASE_RECOVERABLE') == 'true'
    if enabled != enrolled:
        raise ValueError('Use Recover delivery for this manual package; reconcile existing upload state')
    if not enabled:
        if uploaded_ipa is not None:
            raise ValueError('An uploaded IPA snapshot is only used for enrolled upload results')
        return None
    if action is None:
        spec = importlib.util.spec_from_file_location('ios_beta_action', Path(__file__).with_name('ios-action.py'))
        action = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(action)
    delivery = action.recoverable_delivery(store)
    _, owner = delivery.owners()
    recovering = bool(delivery.original_run)
    delivery.workflow(delivery.run_id, RECOVERY if recovering else PRIMARY, 'in_progress')
    params = action.manual_upload_parameters(delivery, unstarted=False)
    sealed = delivery.sealed(owner)
    if (directory != action.directory() or delivery.key != budget or intent.get('parameters') != params
            or sealed is None or sealed.get('archive') != owner or intent['manifestSha256'] != sealed['manifestSha256']):
        raise ValueError('Manual delivery upload does not identify the sealed package and current writer')
    if operation == 'upload-result':
        ipa = private_upload_snapshot(uploaded_ipa, delivery, sealed, action.recovery)
    else:
        ipa = action.recovery.private(directory / sealed['ipa']['name'], file=True)
    expected_digest = sealed['ipa']['sha256']
    if intent['parameters']['ipaSha256'] != expected_digest or action.transport.digest(ipa) != expected_digest:
        raise ValueError('Manual delivery upload IPA differs from the sealed digest')
    return delivery, owner, sealed, action


def main(*, action=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('operation', choices=['export-start', 'seal', 'upload-start', 'upload-authorize',
                                               'upload-check-local', 'upload-result', 'upload-check'])
    parser.add_argument('--directory', type=Path)
    parser.add_argument('--version')
    parser.add_argument('--build')
    parser.add_argument('--profile')
    parser.add_argument('--local-proof')
    parser.add_argument('--uploaded-ipa', type=Path)
    args = parser.parse_args()
    if args.uploaded_ipa is not None and args.operation != 'upload-result':
        parser.error('--uploaded-ipa is only valid for upload-result')
    if args.operation == 'upload-check-local':
        from ios_manual_delivery import check_local_transfer
        proof = json.loads(args.local_proof or '{}')
        if (not isinstance(proof, dict) or set(proof) != {'host_sha256', 'original_archive', 'original_directory'}
                or (proof['original_archive'] is None) != (proof['original_directory'] is None)):
            raise ValueError('Missing final local transfer proof')
        check_local_transfer(proof['host_sha256'], proof['original_archive'], expected_directory=proof['original_directory'])
        return
    if args.operation == 'seal':
        seal(args.directory, os.environ)
        return
    store = records()
    if args.operation == 'export-start':
        payload = dict(source=source(), profile=args.profile, run_id=os.environ.get('GITHUB_RUN_ID'),
                       attempt=os.environ.get('GITHUB_RUN_ATTEMPT'))
        budget = key(args.version, args.build)
        existing = store.read('export-start', budget)
        if existing is not None:
            tag = store.read('tag-delivery', budget) or {}
            if (existing != payload or os.environ.get('GITHUB_EVENT_NAME') != 'push'
                    or tag.get('tag') != f'candidate/ios/v{args.version}.{args.build}-{args.profile}'
                    or tag['tag'] != os.environ.get('RELEASE_TAG') or tag['runId'] != payload['run_id']
                    or tag['attempt'] != payload['attempt'] or store.read('tag-retired', budget) is not None
                    or store.read('package', budget) is not None or store.read('upload-start', budget) is not None):
                raise ValueError('Allocation already recorded; reconcile instead of replaying')
            return
        store.create('export-start', budget, payload)
        return
    manifest = json.loads((args.directory / 'ios-manifest.json').read_text())
    budget = key(manifest['version'], manifest['build'])
    started = args.operation in {'upload-start', 'upload-authorize'}
    filename = 'apple-upload-started.json' if started else 'apple-upload-result.json'
    value = json.loads((args.directory / filename).read_text())
    if started:
        value = {name: item for name, item in value.items() if name not in {'startedAt', 'outcome'}}
    if args.operation in {'upload-result', 'upload-check'}:
        if store.read('upload-start', budget) != value['intent']:
            raise ValueError('Upload terminal differs from permanent intent')
    intent = value['intent'] if args.operation in {'upload-result', 'upload-check'} else value
    if (intent.get('manifestSha256') != hashlib.sha256((args.directory / 'ios-manifest.json').read_bytes()).hexdigest()
            or any(intent.get(name) != manifest.get(name)
                   for name in ['platform', 'applicationId', 'version', 'build', 'profile', 'format'])):
        raise ValueError('Upload record does not identify this package')
    if args.operation == 'upload-check':
        if store.read('upload-result', budget) != value:
            raise ValueError('Permanent upload terminal unavailable; reconcile read-only')
        return
    if args.operation == 'upload-authorize' and (
            store.read('upload-start', budget) != intent or store.read('upload-result', budget) is not None):
        raise ValueError('No unresolved permanent intent for this transfer')
    writer = manual_delivery_writer(store, budget, args.directory, intent, operation=args.operation,
                                    uploaded_ipa=args.uploaded_ipa, action=action)
    if args.operation == 'upload-authorize':
        if writer is None:
            raise ValueError('Final transfer authorization requires an enrolled manual package')
        delivery, owner, sealed, action = writer
        action.require_manual_package_locator(delivery, owner, sealed)
        original, current = delivery.owners()
        if current != owner:
            raise ValueError('Manual delivery owner changed before transfer')
        delivery.check_replaced_export(original, owner)
        relative = str(delivery.attempt(original).relative_to(delivery.root)) if original != owner else None
        from ios_manual_delivery import check_local_transfer
        identity = check_local_transfer(owner['host_sha256'], relative) if relative is not None else None
        print(json.dumps(dict(host_sha256=owner['host_sha256'], original_archive=relative, original_directory=identity)))
    elif writer and args.operation == 'upload-start':
        delivery, owner, sealed, action = writer
        recovering = bool(delivery.original_run)

        def require_upload_start():
            action.require_manual_package_locator(delivery, owner, sealed)
            delivery.assert_current(owner, recovering=recovering)

        require_upload_start()
        store.create(args.operation, budget, value, before_ref=require_upload_start)
        from ios_manual_delivery import RECOVERY, PRIMARY
        delivery.workflow(delivery.run_id, RECOVERY if recovering else PRIMARY, 'in_progress')
        original, current = delivery.owners()
        if current != owner:
            raise ValueError('Manual delivery owner changed after intent; reconcile without sending')
        delivery.check_replaced_export(original, owner)
    else:
        store.create(args.operation, budget, value)


if __name__ == '__main__':
    main()
