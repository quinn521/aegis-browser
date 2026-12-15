import assert from 'node:assert/strict';
import {execFileSync, spawnSync} from 'node:child_process';
import {createHash} from 'node:crypto';
import {mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {dirname, join} from 'node:path';
import {test} from 'node:test';
import YAML from 'yaml';
import {checkPlatformResults, selectPlatformChecks} from '../check-platform-gate.mjs';

const base = 'a'.repeat(40);
const tested = 'b'.repeat(40);
const plan = {
  schemaVersion: 3, tested, rulesSha: base, gate: true, docs: false,
  integrate: true, deep: false, android: true, ios: false, linux: false, macos: false, windows: true,
};
const needs = {
  plan: {result: 'success'}, android: {result: 'success'}, ios: {result: 'skipped'},
  linux: {result: 'skipped'}, macos: {result: 'skipped'}, windows: {result: 'success'},
};

test('platform gate accepts only decisions from the bound policy and tested source', () => {
  assert.deepEqual(selectPlatformChecks(plan, tested, base), ['android', 'windows']);
  assert.throws(() => selectPlatformChecks(plan, base, base), /identity mismatch/u);
  assert.throws(() => selectPlatformChecks({...plan, rulesSha: tested}, tested, base), /identity mismatch/u);
  assert.throws(() => selectPlatformChecks({...plan, schemaVersion: 2}, tested, base), /schema/u);
  assert.throws(() => selectPlatformChecks({...plan, windows: 'true'}, tested, base), /decisions/u);
  assert.throws(() => selectPlatformChecks({...plan, docs: true}, tested, base), /documentation/u);
  assert.throws(() => selectPlatformChecks({...plan, integrate: false}, tested, base), /integration stage/u);
  assert.throws(() => selectPlatformChecks({...plan, android: false, windows: false, deep: true, integrate: false},
    tested, base), /integration stage/u);
  const docs = {...plan, docs: true, integrate: false, android: false, windows: false};
  assert.deepEqual(selectPlatformChecks(docs, tested, base), []);
});

test('selected jobs must succeed and a skipped job is valid only for an unselected platform', () => {
  const required = ['android', 'windows'];
  assert.deepEqual(checkPlatformResults(required, needs),
    {result: 'PASS', required, notApplicable: ['ios', 'linux', 'macos']});
  for (const result of ['failure', 'cancelled', 'timed_out', 'skipped', 'neutral', '']) {
    assert.throws(() => checkPlatformResults(required, {...needs, windows: {result}}), /windows=/u);
  }
  assert.throws(() => checkPlatformResults(required, {...needs, windows: undefined}), /windows=missing/u);
  assert.throws(() => checkPlatformResults(required, {...needs, ios: {result: 'success'}}), /expected skipped/u);
  assert.throws(() => checkPlatformResults(required, {...needs, plan: {result: 'failure'}}), /plan did not succeed/u);
  assert.throws(() => checkPlatformResults(['android', 'android'], needs), /selection/u);
  assert.throws(() => checkPlatformResults(['quality'], needs), /selection/u);
  assert.deepEqual(checkPlatformResults([], {...needs, android: {result: 'skipped'}, windows: {result: 'skipped'}}).required, []);
});

test('Android installs the module toolchain for local Go tests and linking', () => {
  const {jobs: {android}} = YAML.parse(readFileSync('.github/workflows/platform-gate.yml', 'utf8'));
  const setup = android.steps.find(step => step.uses?.startsWith('actions/setup-go@'));
  assert.deepEqual(setup.with, {
    'go-version-file': 'apps/browser/access-android-core/go.mod',
    'cache-dependency-path': 'apps/browser/access-android-core/go.sum',
  });
  const core = android.steps.filter(step => step['working-directory'] === 'apps/browser/access-android-core');
  assert.deepEqual(core.map(step => step.env.GOTOOLCHAIN), ['local', 'local']);
});

test('the observational check is separate from quality and always summarizes its own five jobs', () => {
  const workflow = YAML.parse(readFileSync('.github/workflows/platform-gate.yml', 'utf8'));
  assert.deepEqual(Object.keys(workflow.on).sort(), ['pull_request', 'push']);
  for (const trigger of Object.values(workflow.on)) {
    assert.deepEqual(trigger.branches, ['develop', 'main']);
    assert.ok(!trigger.paths && !trigger['paths-ignore']);
  }
  assert.deepEqual(workflow.on.pull_request.types,
    ['opened', 'reopened', 'synchronize', 'ready_for_review', 'converted_to_draft']);
  assert.deepEqual(workflow.permissions, {contents: 'read'});
  const summary = workflow.jobs['platform-summary'];
  assert.deepEqual(summary.needs, ['plan', 'android', 'ios', 'linux', 'macos', 'windows']);
  assert.match(summary.if, /always\(\).*draft\) == 'false'/u);
  assert.match(summary.name, /'platform-gate'.*'platform-deferred-draft-or-missing-metadata'/u);
  const planning = workflow.jobs.plan.steps.find(step => step.id === 'route').run;
  assert.match(planning, /git show "\$rules:scripts\/ci\/platform-impact\.mjs"/u);
  assert.match(planning, /git show "\$rules:scripts\/ci\/check-platform-gate\.mjs"/u);
  for (const name of ['android', 'ios', 'linux', 'macos', 'windows']) {
    const job = Object.entries(workflow.jobs).find(([id]) => id === name)[1];
    assert.equal(job.needs, 'plan');
    assert.match(job.if, /needs\.plan\.result == 'success'/u);
    assert.ok(job.if.includes("'" + name + "'"));
    assert.ok(!('continue-on-error' in job));
  }
  const android = workflow.jobs.android.steps.find(step => step.name === 'Run Android host, pin and release regressions');
  assert.match(android.run, /python3 -B scripts\/ci\/check-android-platform-inputs\.py/u);
  assert.match(android.run, /^python3 -B apps\/browser\/scripts\/ci\/android_apk_test\.py$/mu);
  assert.match(android.run, /node apps\/browser\/scripts\/write-build-identity\.mjs --self-test/u);
  assert.match(android.run, /node --test scripts\/ci\/tests\/android-\*\.test\.mjs/u);
  assert.ok(workflow.jobs.android.steps.some(step => step.run === 'pnpm install --frozen-lockfile --ignore-scripts'));
  const ios = workflow.jobs.ios.steps.find(step => step.name === 'Run iOS release and WebExtension contracts');
  for (const fixture of [
    'test_verify_ios_archive.py', 'test_verify_signed_ios.py', 'test_verify_ios_dsyms.py',
    'test_development_signing.py', 'test_development_key_access.py',
    'test_verify_ipa.py', 'test_hosted_signing.py', 'test_cloud_archive.py',
    'test_native_signing_session.py', 'test_artifact_transport.py', 'test_product_delivery.py',
    'test_private_alpha_inputs.py',
  ]) assert.ok(ios.run.includes('scripts/release/' + fixture), fixture);
  assert.match(ios.run, /generate-tracker-rules\.mjs --check/u);
  assert.ok(workflow.jobs.ios.steps.some(step => step.run === 'pnpm install --frozen-lockfile --ignore-scripts'));
  const macos = workflow.jobs.macos.steps.find(step => step.name === 'Run standalone Access and DMG contracts');
  for (const fixture of ['test_macos_dmg.py', 'test_macos_stable_matrix.py', 'test_macos_developer_id.py', 'test_macos_stable.py']) {
    assert.ok(macos.run.includes('scripts/release/' + fixture), fixture);
  }
  assert.match(macos.run, /bash scripts\/release\/macos-access-tests\.sh/u);
  const coveragePath = '.github/workflows/other-platform-coverage.yml';
  assert.equal(workflow.jobs.linux.uses, './' + coveragePath);
  assert.deepEqual(workflow.jobs.linux.with, {lane: 'linux'});
  assert.deepEqual(workflow.jobs.windows.with, {lane: 'windows'});
  assert.ok(!('secrets' in workflow.jobs.windows));
  const reviewedRevision = 'e6904be50d04d8514fef7432a7cd9f80a645dc59';
  assert.equal(workflow.jobs.windows.uses, `gcsagroup/aegis-browser/${coveragePath}@${reviewedRevision}`);
  const nativeCoverage = YAML.parse(readFileSync(coveragePath, 'utf8'));
  const {concurrency, defaults, env, jobs, on, permissions} = nativeCoverage;
  assert.deepEqual(permissions, {contents: 'read'});
  const windowsContract = {
    concurrency, defaults, env, permissions,
    workflowCall: on.workflow_call,
    shellCondition: jobs['shell-coverage'].if,
    powershellCoverage: jobs['powershell-coverage'],
    laneResult: jobs['lane-result'],
  };
  // SHA-256 of this contract from the reviewed workflow revision.
  const reviewedDigest = '339608c6d41b49f6537a717956992edd32434c21d13dbeb4e326f0b3ea14517c';
  assert.equal(createHash('sha256').update(JSON.stringify(windowsContract)).digest('hex'),
    reviewedDigest, 'Update the reviewed Windows workflow revision and contract digest together');
  const windowsCandidate = nativeCoverage.jobs['powershell-coverage'].steps.find(step =>
    step.name === 'Test candidate orchestration on Windows');
  assert.equal(windowsCandidate.env.PYTHONUTF8, '1');
  assert.match(windowsCandidate.run, /unittest discover -s apps\/browser\/scripts\/ci/u);
  assert.match(windowsCandidate.run, /release-contract_test\.py/u);
  const report = nativeCoverage.jobs['lane-result'];
  assert.deepEqual(report.needs, ['shell-coverage', 'powershell-coverage']);
  assert.match(report.steps[0].run, /test "\$LINUX_RESULT" = success && test "\$WINDOWS_RESULT" = skipped/u);
  assert.match(report.steps[0].run, /test "\$WINDOWS_RESULT" = success && test "\$LINUX_RESULT" = skipped/u);
});

test('Android requires all named root fixtures on disposable Ubuntu and rejects skips', () => {
  const {jobs: {android}} = YAML.parse(readFileSync('.github/workflows/platform-gate.yml', 'utf8'));
  const ordinary = android.steps.find(step => step.name === 'Run Android host, pin and release regressions');
  const privileged = android.steps.find(step => step.name === 'Require Android split-account and locked-output regressions');
  assert.equal(android['runs-on'], 'ubuntu-24.04');
  assert.equal(privileged.shell, 'bash');
  assert.equal(privileged.if, undefined);
  assert.equal(privileged['continue-on-error'], undefined);
  assert.doesNotMatch(ordinary.run, /\bsudo\b/u);
  const archive = privileged.run.match(/git archive "\$GITHUB_SHA" -- ([^\n]+) \|\n\s+sudo \/usr\/bin\/tar -x --no-same-owner/u);
  assert.ok(archive, 'privileged fixtures must come from the tested commit archive');
  assert.deepEqual(archive[1].split(' '), [
    'apps/browser/scripts', 'apps/browser/config/source-identity-excludes',
    'scripts/release', 'scripts/dev/chromium_access_gtests.py',
  ]);
  assert.match(privileged.run, /sudo \/usr\/bin\/install -d -m 0755 -- "\$fixture_root\/home"/u);
  assert.match(privileged.run, /trap 'sudo \/usr\/bin\/rm -rf -- "\$fixture_root"' EXIT/u);
  execFileSync('bash', ['-n'], {input: privileged.run});
  const runner = privileged.run.match(/sudo \/usr\/bin\/unshare --mount --propagation private (\/usr\/bin\/env -i[\s\S]+)$/u)?.[1];
  assert.ok(runner, 'strict test runner must be executed within the privileged step');

  const root = mkdtempSync(join(tmpdir(), 'platform-gate-root-fixtures-'));
  try {
    const ci = join(root, 'apps/browser/scripts/ci');
    const release = join(root, 'scripts/release');
    mkdirSync(ci, {recursive: true});
    mkdirSync(release, {recursive: true});
    mkdirSync(join(root, 'home'));
    const cipdModule = join(ci, 'android_cipd_test.py');
    const cipdClasses = `import os
from pathlib import Path
import unittest
class VerifiedSyncRealUidTests(unittest.TestCase):
    def test_verified_sync_registered_site_with_real_uids(self):
        self.assertEqual(Path(os.environ['HOME']).resolve(), Path.cwd() / 'home')
        self.assertTrue(os.access(os.environ['HOME'], os.R_OK | os.X_OK))
        self.assertNotIn('AEGIS_PLATFORM_GATE_AMBIENT', os.environ)

class DesktopSiteRealUidTests(unittest.TestCase):
`;
    writeFileSync(join(ci, 'android_build_snapshot_test.py'), `import unittest
class SnapshotTests(unittest.TestCase):
    def test_coordination_and_counter_work_through_bind_aliases_for_a_separate_builder(self): pass
    def test_distinct_accounts_cannot_change_verified_private_inputs(self): pass
    def test_real_node_cli_rejects_missing_provider_forged_seal_and_unheld_fd8(self): pass
`);
    writeFileSync(join(release, 'test_android_release_matrix.py'), `import unittest
class DeliveryCommandMatrix(unittest.TestCase):
    def test_real_uid_legacy_reservation_refuses_cleanup_then_retries_after_admin_migration(self): pass
`);
    const desktopCase = 'test_split_owner_build_apply_and_gtests_keep_the_site_lease';
    for (const [fixture, expected] of [
      [`    def ${desktopCase}(self): pass\n`, 0],
      [`    def ${desktopCase}(self): self.skipTest('required fixture skipped')\n`, 1],
      [`    @unittest.expectedFailure\n    def ${desktopCase}(self): self.fail()\n`, 1],
      [`    def test_wrong_name(self): pass\n`, 1],
    ]) {
      writeFileSync(cipdModule, cipdClasses + fixture);
      const result = spawnSync('bash', ['-e', '-c', `
fixture_root=$1
python_bin="$(command -v python3)"
node_bin="$(command -v node)"
${runner}`, 'fixture', root], {
        encoding: 'utf8',
        env: {...process.env, AEGIS_PLATFORM_GATE_AMBIENT: 'discard'},
      });
      assert.equal(result.status, expected, result.stderr || result.error?.message);
      assert.match(result.stderr, /Ran 6 tests/u);
      if (expected) assert.match(result.stderr, /must run and pass without skips/u);
    }
  } finally {
    rmSync(root, {recursive: true, force: true});
  }
});

test('the workflow uses the actual merge parent and fails when the trusted base lacks a gate', () => {
  const workflow = YAML.parse(readFileSync('.github/workflows/platform-gate.yml', 'utf8'));
  const command = workflow.jobs.plan.steps.find(step => step.id === 'route').run;
  const root = mkdtempSync(join(tmpdir(), 'aegis-platform-gate-'));
  const git = (...args) => execFileSync('git', ['-c', 'commit.gpgsign=false', '-c', 'core.hooksPath=/dev/null', ...args],
    {cwd: root, encoding: 'utf8', stdio: ['ignore', 'pipe', 'pipe']}).trim();
  const save = (name, value) => {
    const file = join(root, name);
    mkdirSync(dirname(file), {recursive: true});
    writeFileSync(file, value);
  };
  const run = (env) => {
    save('.git/platform-job-outputs', '');
    return spawnSync('bash', ['-e', '-o', 'pipefail', '-c', command], {
      cwd: root,
      encoding: 'utf8',
      env: {
        ...process.env, GITHUB_EVENT_NAME: 'pull_request', GITHUB_SHA: git('rev-parse', 'HEAD'),
        RUNNER_TEMP: join(root, '.git'), GITHUB_OUTPUT: join(root, '.git', 'platform-job-outputs'), ...env,
      },
    });
  };
  try {
    git('init', '-b', 'main');
    git('config', 'user.name', 'CI fixture');
    git('config', 'user.email', 'fixture@example.invalid');
    save('README.md', 'baseline\n');
    git('add', 'README.md');
    git('commit', '-m', 'docs: baseline before platform gate');
    const oldBase = git('rev-parse', 'HEAD');
    for (const name of ['scripts/ci/platform-impact.mjs', 'scripts/ci/check-platform-gate.mjs']) {
      save(name, readFileSync(name, 'utf8'));
    }
    git('add', 'scripts');
    git('commit', '-m', 'ci: register platform CI');
    const trustedBase = git('rev-parse', 'HEAD');
    git('checkout', '-b', 'candidate');
    save('apps/browser/ci-pins/android.json', '{}\n');
    git('add', 'apps');
    git('commit', '-m', 'chore: update Android pin');
    const head = git('rev-parse', 'HEAD');
    git('checkout', 'main');
    git('merge', '--no-ff', 'candidate', '-m', 'test: integrate candidate');
    const tested = git('rev-parse', 'HEAD');

    const event = {PR_HEAD: head, PR_BASE: oldBase, ROUTE_PUSH_BEFORE: '', CI_LIGHTWEIGHT_ADMITTED: 'false'};
    save('.git/pr-event.json', JSON.stringify({pull_request: {base: {sha: oldBase}, head: {sha: head}}}));
    save('scripts/ci/platform-impact.mjs', 'throw new Error("candidate router must not run");');
    const prEnv = {...event, GITHUB_EVENT_PATH: join(root, '.git', 'pr-event.json')};
    const result = run(prEnv);
    assert.equal(result.status, 0, result.stderr);
    assert.equal(readFileSync(join(root, '.git', 'platform-job-outputs'), 'utf8'),
      'required=["android"]\nrules=' + trustedBase + '\n');
    const plan = JSON.parse(readFileSync(join(root, '.git', 'platform-plan.json'), 'utf8'));
    assert.equal(plan.tested, tested);
    assert.equal(plan.base, trustedBase);
    assert.equal(plan.head, head);
    assert.notEqual(run({...prEnv, PR_HEAD: oldBase}).status, 0);

    git('restore', 'scripts/ci/platform-impact.mjs');
    git('checkout', '--detach', oldBase);
    git('merge', '--no-ff', 'candidate', '-m', 'test: bootstrap platform gate');
    assert.match(run(prEnv).stdout, /trusted base predates platform-gate/u);
    assert.equal(readFileSync(join(root, '.git', 'platform-job-outputs'), 'utf8'), '');
  } finally {
    rmSync(root, {recursive: true, force: true});
  }
});
