import assert from 'node:assert/strict';
import {spawnSync} from 'node:child_process';
import {existsSync, mkdtempSync, mkdirSync, readFileSync, rmSync, writeFileSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import test from 'node:test';
import {parse} from 'yaml';

const UPSTREAM = 'gcsagroup/aegis-browser';
const FORK = 'quinn521/aegis-browser';
const SHA = 'a'.repeat(40);

function readWorkflow(name) {
  const path = `.github/workflows/${name}.yml`;
  const raw = readFileSync(path, 'utf8');
  return {raw, doc: parse(raw)};
}

test('ios-fork-access removes fork Alpha packaging and obsolete promote branch while retaining CI contracts and simulator', () => {
  const {raw, doc} = readWorkflow('ios-fork-access');
  assert(!raw.includes('Alpha package'), 'fork access workflow must not expose Alpha package input');
  assert(!raw.includes('ios-internal-archive.sh'), 'fork access workflow must not invoke internal archive script');
  assert(!raw.includes('upload-artifact'), 'fork access workflow must not upload build deliverables');
  assert(!raw.includes('promote/ios-access-closed-loop-2cd7'), 'obsolete promote branch trigger must be removed');
  assert.equal(doc.jobs.internal, undefined, 'internal archive job must be isolated out of ios-fork-access');
  assert.equal(doc.on.workflow_dispatch?.inputs?.version, undefined);
  assert.equal(doc.on.workflow_dispatch?.inputs?.build, undefined);
  assert(doc.jobs.contracts, 'ordinary contract CI job must remain');
  assert(doc.jobs.simulator, 'ordinary simulator test job must remain');
  assert(doc.jobs.simulator.steps.some(step => step.run?.includes('ios-access-tests.sh')));
});

test('upstream Alpha internal archive is isolated to an upstream-only workflow', () => {
  const path = '.github/workflows/ios-alpha-internal-archive.yml';
  assert(existsSync(path), 'upstream Alpha internal archive must be isolated to its own workflow');
  const {raw, doc} = readWorkflow('ios-alpha-internal-archive');
  assert(!raw.includes(FORK), 'upstream Alpha workflow must never reference the fork');
  assert.deepEqual(Object.keys(doc.on), ['workflow_dispatch']);
  assert(doc.jobs.internal, 'isolated workflow must define the internal archive job');
  assert(doc.jobs.internal.if.includes(`github.repository == '${UPSTREAM}'`),
    'isolated Alpha archive must be restricted strictly to canonical upstream');
});

test('ios-release-validation blocks fork manual archive while preserving upstream validation', () => {
  const {doc} = readWorkflow('ios-release-validation');
  assert(doc.jobs['ios-archive'].if.includes(`github.repository == '${UPSTREAM}'`),
    'ios-archive must reject manual dispatch on forks');
  assert(doc.jobs['cloud-poc'].if.includes(`github.repository == '${UPSTREAM}'`),
    'cloud-poc must stay restricted to canonical upstream');
});

test('macos-delivery forbids fork packaging, signing, and internal DMG while gating fork Access tests on ubuntu admission', () => {
  const {raw, doc} = readWorkflow('macos-delivery');
  assert(!raw.includes('promote/ios-access-closed-loop-2cd7'), 'obsolete promote branch trigger must be removed');
  for (const jobId of ['impact', 'admission', 'package', 'internal-dmg']) {
    const guard = doc.jobs[jobId]?.if ?? '';
    assert(guard.includes(`github.repository == '${UPSTREAM}'`), `${jobId} must require canonical upstream`);
    assert(!guard.includes(FORK), `${jobId} must not admit the fork`);
  }
  const forkAdmission = doc.jobs['fork-access-admission'];
  assert(forkAdmission, 'macos-delivery must define a dedicated ubuntu fork-access-admission job');
  assert.equal(forkAdmission['runs-on'], 'ubuntu-24.04', 'fork-access-admission must run on ubuntu before self-hosted dispatch');
  const forkGuard = forkAdmission.if ?? '';
  assert(forkGuard.includes(`github.repository == '${FORK}'`), 'fork-access-admission must restrict to designated fork');
  assert(forkGuard.includes("inputs.operation == 'Access tests'"), 'fork-access-admission must permit only Access tests');
  assert(forkGuard.includes("github.ref == 'refs/heads/main'") && forkGuard.includes("github.ref == 'refs/heads/develop'"),
    'fork-access-admission must restrict source ref to main/develop');
  assert.equal(forkAdmission.outputs?.attempt, '${{ steps.admit.outputs.attempt }}',
    'fork-access-admission must forward attempt strictly from the admit step output');
  const admitStep = forkAdmission.steps.find(step => step.id === 'admit');
  assert(admitStep, 'fork-access-admission must define the admit step');
  const admitRun = admitStep.run ?? '';
  const operatorIndex = admitRun.indexOf('node scripts/ci/macos-operator.mjs --context access-test');
  assert(operatorIndex >= 0,
    'fork-access-admission must verify admins, repo ID, ref, and runner label via macos-operator.mjs --context access-test');
  const attemptOutputMatch = admitRun.match(/printf\s+'attempt=%s\\n'\s+"\$GITHUB_RUN_ATTEMPT"\s+>>\s+"\$GITHUB_OUTPUT"/);
  assert(attemptOutputMatch && attemptOutputMatch.index > operatorIndex,
    'admit step must printf GITHUB_RUN_ATTEMPT to GITHUB_OUTPUT after macos-operator.mjs succeeds');
  for (const step of forkAdmission.steps) {
    if (step.id !== 'admit') {
      assert(!(step.run ?? '').includes('attempt='), 'only the admit step may write the attempt output');
    }
  }
  assert(!forkAdmission.steps.some(step => step.run?.includes('macos-dmg.py')),
    'fork-access-admission must not invoke packaging planner macos-dmg.py');
  assert.deepEqual(doc.jobs['access-tests']?.needs, ['admission', 'fork-access-admission'],
    'access-tests must depend on both upstream admission and fork-access-admission');
  const accessGuard = doc.jobs['access-tests']?.if ?? '';
  assert(accessGuard.includes(`github.repository == '${UPSTREAM}' && needs.admission.result == 'success'`),
    'upstream access-tests must require upstream admission success');
  assert(accessGuard.includes(`github.repository == '${FORK}' && needs.fork-access-admission.result == 'success' && inputs.operation == 'Access tests'`),
    'fork access-tests must require fork-access-admission success for pure Access tests');
  assert(accessGuard.includes('needs.fork-access-admission.outputs.attempt == github.run_attempt'),
    'fork access-tests must require fork-access-admission attempt to match github.run_attempt');
  assert(!accessGuard.includes('Package DMG') && !accessGuard.includes('Internal DMG'),
    'access-tests fork route must not match packaging operations');
  const accessRunner = String(doc.jobs['access-tests']?.['runs-on'] ?? '');
  assert(!accessRunner.includes('vars.AEGIS_MACOS_RUNNER_LABEL') && !accessRunner.includes('vars.AEGIS_IOS_RUNNER_LABEL'),
    'access-tests runs-on must not fall back to raw runner label variables when admission is skipped');
  assert(accessRunner.includes("needs.admission.result == 'success' && needs.admission.outputs.runner"),
    'upstream access-tests must resolve runner strictly from successful upstream admission');
  assert(accessRunner.includes("needs.fork-access-admission.result == 'success' && needs.fork-access-admission.outputs.runner"),
    'fork access-tests must resolve runner strictly from successful fork-access-admission');
});

function evaluateWorkflowCondition(expr, ctx) {
  const inner = expr.trim().replace(/^\$\{\{\s*/, '').replace(/\s*\}\}$/, '');
  const tokens = [];
  let i = 0;
  while (i < inner.length) {
    if (/\s/.test(inner[i])) {
      i += 1;
      continue;
    }
    if (inner.startsWith('&&', i) || inner.startsWith('||', i) || inner.startsWith('==', i) || inner.startsWith('!=', i)) {
      tokens.push({type: 'op', value: inner.slice(i, i + 2)});
      i += 2;
      continue;
    }
    if (inner[i] === '(' || inner[i] === ')' || inner[i] === '!') {
      tokens.push({type: inner[i], value: inner[i]});
      i += 1;
      continue;
    }
    if (inner[i] === "'") {
      let j = i + 1;
      while (j < inner.length && inner[j] !== "'") j += 1;
      assert(j < inner.length, `Unterminated string in workflow expression: ${inner}`);
      tokens.push({type: 'str', value: inner.slice(i + 1, j)});
      i = j + 1;
      continue;
    }
    const match = inner.slice(i).match(/^(?:cancelled\(\)|[A-Za-z_][A-Za-z0-9_.-]*)/);
    assert(match, `Unexpected token in workflow expression: ${inner.slice(i)}`);
    tokens.push({type: 'id', value: match[0]});
    i += match[0].length;
  }
  let pos = 0;
  const peek = () => tokens[pos];
  const next = () => tokens[pos++];
  function parseOr() {
    let left = parseAnd();
    while (peek()?.type === 'op' && peek().value === '||') {
      next();
      const right = parseAnd();
      left = Boolean(left || right);
    }
    return left;
  }
  function parseAnd() {
    let left = parseCmp();
    while (peek()?.type === 'op' && peek().value === '&&') {
      next();
      const right = parseCmp();
      left = Boolean(left && right);
    }
    return left;
  }
  function parseCmp() {
    let left = parseUnary();
    if (peek()?.type === 'op' && (peek().value === '==' || peek().value === '!=')) {
      const op = next().value;
      const right = parseUnary();
      return op === '==' ? left === right : left !== right;
    }
    return left;
  }
  function parseUnary() {
    if (peek()?.type === '!') {
      next();
      return !parseUnary();
    }
    return parsePrimary();
  }
  function parsePrimary() {
    const tok = next();
    assert(tok, `Unexpected end of workflow expression: ${inner}`);
    if (tok.type === '(') {
      const value = parseOr();
      assert.equal(next()?.type, ')', `Missing ')' in workflow expression: ${inner}`);
      return value;
    }
    if (tok.type === 'str') return tok.value;
    if (tok.type === 'id') {
      if (tok.value === 'cancelled()') return Boolean(ctx.cancelled);
      assert(Object.hasOwn(ctx, tok.value), `Unmocked context key: ${tok.value}`);
      return ctx[tok.value];
    }
    assert.fail(`Unexpected token ${tok.type}:${tok.value}`);
  }
  const result = parseOr();
  assert.equal(pos, tokens.length, `Trailing tokens in workflow expression: ${inner}`);
  return Boolean(result);
}

test('macos-delivery fork access-tests rejects stale or missing admission attempt while allowing current attempt and preserving upstream', () => {
  const {doc} = readWorkflow('macos-delivery');
  const condition = doc.jobs['access-tests']?.if ?? '';
  const baseFork = {
    cancelled: false,
    'github.event_name': 'workflow_dispatch',
    'github.repository': FORK,
    'github.ref': 'refs/heads/main',
    'github.run_attempt': '2',
    'inputs.operation': 'Access tests',
    'needs.admission.result': 'skipped',
    'needs.fork-access-admission.result': 'success',
  };
  assert.equal(
    evaluateWorkflowCondition(condition, {...baseFork, 'needs.fork-access-admission.outputs.attempt': '1'}),
    false,
    'stale fork admission attempt from a prior run attempt must be rejected',
  );
  assert.equal(
    evaluateWorkflowCondition(condition, {...baseFork, 'needs.fork-access-admission.outputs.attempt': undefined}),
    false,
    'missing fork admission attempt output must be rejected',
  );
  assert.equal(
    evaluateWorkflowCondition(condition, {...baseFork, 'needs.fork-access-admission.outputs.attempt': ''}),
    false,
    'empty fork admission attempt output must be rejected',
  );
  assert.equal(
    evaluateWorkflowCondition(condition, {...baseFork, 'needs.fork-access-admission.outputs.attempt': '2'}),
    true,
    'current fork admission attempt matching github.run_attempt must be allowed',
  );
  assert.equal(
    evaluateWorkflowCondition(condition, {
      ...baseFork,
      'github.ref': 'refs/heads/develop',
      'github.run_attempt': '1',
      'needs.fork-access-admission.outputs.attempt': '1',
    }),
    true,
    'matching attempt 1 on develop must be allowed',
  );
  assert.equal(
    evaluateWorkflowCondition(condition, {
      cancelled: false,
      'github.event_name': 'workflow_dispatch',
      'github.repository': UPSTREAM,
      'github.ref': 'refs/heads/main',
      'github.run_attempt': '2',
      'inputs.operation': 'Access tests',
      'needs.admission.result': 'success',
      'needs.fork-access-admission.result': 'skipped',
      'needs.fork-access-admission.outputs.attempt': undefined,
    }),
    true,
    'upstream access-tests behavior must remain unchanged',
  );
});

test('ios-delivery-full gates canonical upstream before calling ios-delivery and passing secrets', () => {
  const {doc} = readWorkflow('ios-delivery-full');
  const guard = doc.jobs.delivery?.if ?? '';
  assert(guard.includes(`github.repository == '${UPSTREAM}'`),
    'ios-delivery-full must reject forks before invoking reusable ios-delivery');
});

test('android-delivery-backend gates canonical upstream main and removes fork rehearsal variables', () => {
  const {raw, doc} = readWorkflow('android-delivery-backend');
  const guard = doc.jobs.admission?.if ?? '';
  assert(guard.includes(`github.repository == '${UPSTREAM}'`), 'android backend admission must require canonical upstream');
  assert(guard.includes("github.ref == 'refs/heads/main'"), 'android backend admission must require main');
  for (const forbidden of [
    'AEGIS_RELEASE_REHEARSAL',
    'AEGIS_RELEASE_TEST_REPOSITORY_ID',
    'AEGIS_ANDROID_REHEARSAL_ENABLED',
    'AEGIS_ANDROID_REHEARSAL_SOURCE_SHA',
  ]) {
    assert(!raw.includes(forbidden), `android backend must not keep fork rehearsal variable ${forbidden}`);
  }
});

test('chromium-candidate restricts all deliverable build and summary jobs to canonical upstream', () => {
  const {doc} = readWorkflow('chromium-candidate');
  for (const [jobId, job] of Object.entries(doc.jobs)) {
    const guard = job.if ?? '';
    assert(guard.includes(`github.repository == '${UPSTREAM}'`),
      `chromium-candidate/${jobId} must require canonical upstream`);
    assert(!guard.includes(FORK), `chromium-candidate/${jobId} must not admit the fork`);
  }
});

test('all upstream-exclusive CD workflows reject forks at entry', () => {
  const workflows = [
    ['ios-delivery', 'admission'],
    ['ios-delivery-full', 'delivery'],
    ['ios-delivery-bot', 'controller'],
    ['ios-github-release', 'preview'],
    ['ios-development-verification', 'admission'],
    ['ios-clear-empty-upload', 'clear'],
    ['android-delivery', 'delivery'],
    ['android-delivery-full', 'delivery'],
    ['android-delivery-backend', 'admission'],
    ['android-delivery-bot', 'controller'],
    ['android-github-release', 'preview'],
    ['macos-stable', 'plan'],
  ];
  for (const [name, entryJob] of workflows) {
    const {raw, doc} = readWorkflow(name);
    assert(!raw.includes(FORK), `${name}.yml must not reference fork repository`);
    assert((doc.jobs[entryJob]?.if ?? '').includes(`github.repository == '${UPSTREAM}'`),
      `${name}.yml/${entryJob} must require canonical upstream`);
  }
});

test('macos-operator separates upstream delivery from strict fork access-test admission', async () => {
  const {requireMacosAdministrator} = await import('../macos-operator.mjs');
  const actor = {id: 7, login: 'original', type: 'User'};
  const baseEnv = {
    GH_TOKEN: 'fixture-token',
    GITHUB_ACTIONS: 'true',
    GITHUB_RUN_ID: '200',
    GITHUB_RUN_ATTEMPT: '1',
    GITHUB_SHA: SHA,
    GITHUB_EVENT_NAME: 'workflow_dispatch',
    GITHUB_REF: 'refs/heads/main',
    GITHUB_ACTOR: actor.login,
    GITHUB_ACTOR_ID: String(actor.id),
    GITHUB_TRIGGERING_ACTOR: actor.login,
  };
  const makeApi = (repo, id, branch = 'main') => async (name, path) => {
    assert.equal(name, repo);
    if (path === '') return {id, full_name: repo};
    if (path === '/actions/runs/200') {
      return {
        id: 200, run_attempt: 1, head_sha: SHA, head_branch: branch, event: 'workflow_dispatch',
        path: '.github/workflows/macos-delivery.yml', repository: {full_name: repo, id},
        actor, triggering_actor: actor,
      };
    }
    if (path.startsWith('/collaborators?')) return [{...actor, permissions: {admin: true}}];
    throw new Error(`Unexpected API path ${path}`);
  };
  await assert.rejects(
    requireMacosAdministrator({
      environment: {...baseEnv, GITHUB_REPOSITORY: FORK, GITHUB_REPOSITORY_ID: '1363949860'},
      api: makeApi(FORK, 1363949860),
    }),
    /canonical upstream/iu,
  );
  await assert.rejects(
    requireMacosAdministrator({
      environment: {...baseEnv, GITHUB_REPOSITORY: '', GITHUB_REPOSITORY_ID: '1348409663'},
      api: async () => { throw new Error('must fail closed before API calls'); },
    }),
    /canonical upstream/iu,
  );
  const accessResult = await requireMacosAdministrator({
    context: 'access-test',
    environment: {
      ...baseEnv,
      GITHUB_REPOSITORY: FORK,
      GITHUB_REPOSITORY_ID: '1363949860',
      GITHUB_REF: 'refs/heads/develop',
      MACOS_OPERATION: 'Access tests',
      AEGIS_MACOS_RUNNER_LABEL: 'aegis-fork-mac',
    },
    api: makeApi(FORK, 1363949860, 'develop'),
  });
  assert.equal(accessResult.authorized, true);
  assert.equal(accessResult.runner, JSON.stringify(['self-hosted', 'macOS', 'ARM64', 'aegis-fork-mac']));
  await assert.rejects(
    requireMacosAdministrator({
      context: 'access-test',
      environment: {
        ...baseEnv,
        GITHUB_REPOSITORY: UPSTREAM,
        GITHUB_REPOSITORY_ID: '1348409663',
        MACOS_OPERATION: 'Access tests',
        AEGIS_MACOS_RUNNER_LABEL: 'aegis-mac',
      },
      api: async () => { throw new Error('must fail closed before API calls'); },
    }),
    /designated fork/iu,
  );
  await assert.rejects(
    requireMacosAdministrator({
      context: 'access-test',
      environment: {
        ...baseEnv,
        GITHUB_REPOSITORY: FORK,
        GITHUB_REPOSITORY_ID: '1363949860',
        MACOS_OPERATION: 'Package DMG',
        AEGIS_MACOS_RUNNER_LABEL: 'aegis-fork-mac',
      },
      api: async () => { throw new Error('must fail closed before API calls'); },
    }),
    /Access tests/u,
  );
});

test('macOS and iOS internal packaging wrappers reject fork and identity-missing Actions runs without defaulting to fork or upstream', () => {
  const internalDmg = readFileSync('scripts/release/macos-internal-dmg.sh', 'utf8');
  assert(!internalDmg.includes(FORK), 'macos-internal-dmg.sh must not default to fork repository');
  assert(!internalDmg.includes('aegis-ios-fork-migration'), 'macos-internal-dmg.sh must not default to fork runner label');
  assert(!internalDmg.includes(`:-${UPSTREAM}`), 'macos-internal-dmg.sh must not fail open by defaulting to upstream');

  const root = mkdtempSync(join(tmpdir(), 'aegis-fork-no-cd-'));
  try {
    const appRoot = join(root, 'out');
    mkdirSync(join(appRoot, 'Aegis Browser.app/Contents/MacOS'), {recursive: true});
    writeFileSync(join(appRoot, 'Aegis Browser.app/Contents/Info.plist'), 'plist');
    for (const [script, extraEnv] of [
      ['scripts/release/macos-internal-dmg.sh', {AEGIS_MACOS_APP_ROOT: appRoot, MACOS_OUTPUT_DIR: join(root, 'pkg-fork')}],
      ['scripts/release/macos-rebuild-dmg.sh', {CHROMIUM_ROOT: join(root, 'nonexistent')}],
    ]) {
      const result = spawnSync('bash', [script, '0.8.0', 'arm64'], {
        encoding: 'utf8',
        env: {...process.env, GITHUB_REPOSITORY: FORK, GITHUB_ACTIONS: 'true', ...extraEnv},
      });
      assert.equal(result.status, 2, `${script} must reject fork repository early: ${result.stdout}${result.stderr}`);
      assert.match(result.stderr, /canonical upstream/iu);
    }
    const macosActionsMissingRepo = spawnSync('bash', ['scripts/release/macos-internal-dmg.sh', '0.8.0', 'arm64'], {
      encoding: 'utf8',
      env: {
        ...process.env,
        GITHUB_ACTIONS: 'true',
        GITHUB_REPOSITORY: '',
        MACOS_SIGNING_MODE: 'ad-hoc',
        AEGIS_MACOS_APP_ROOT: appRoot,
        MACOS_OUTPUT_DIR: join(root, 'pkg-missing-repo'),
      },
    });
    assert.notEqual(macosActionsMissingRepo.status, 0,
      'macos-internal-dmg.sh must fail closed when GITHUB_REPOSITORY is unset in Actions');
    assert.match(macosActionsMissingRepo.stderr, /canonical upstream/iu);
    const rebuildActionsMissingRepo = spawnSync(
      'bash',
      ['scripts/release/macos-rebuild-dmg.sh', '0.8.0', 'arm64', '--ad-hoc-cd'],
      {
        encoding: 'utf8',
        env: {
          ...process.env,
          GITHUB_ACTIONS: 'true',
          GITHUB_REPOSITORY: '',
          CHROMIUM_ROOT: join(root, 'nonexistent'),
          DEPOT_TOOLS_DIR: join(root, 'nonexistent-depot'),
        },
      },
    );
    assert.equal(rebuildActionsMissingRepo.status, 2,
      'macos-rebuild-dmg.sh --ad-hoc-cd must reject missing repository in Actions');
    assert.match(rebuildActionsMissingRepo.stderr, /canonical upstream/iu);
    const iosFork = spawnSync('bash', ['scripts/release/ios-internal-archive.sh', '0.8.0', '1', 'alpha'], {
      encoding: 'utf8',
      env: {...process.env, GITHUB_ACTIONS: 'true', GITHUB_REPOSITORY: FORK},
    });
    assert.equal(iosFork.status, 2, `ios-internal-archive.sh must reject fork Actions: ${iosFork.stdout}${iosFork.stderr}`);
    assert.match(iosFork.stderr, /canonical upstream/iu);
    const iosUnset = spawnSync('bash', ['scripts/release/ios-internal-archive.sh', '0.8.0', '1', 'alpha'], {
      encoding: 'utf8',
      env: {...process.env, GITHUB_ACTIONS: 'true', GITHUB_REPOSITORY: ''},
    });
    assert.equal(iosUnset.status, 2, `ios-internal-archive.sh must fail closed when GITHUB_REPOSITORY is unset in Actions`);
  } finally {
    rmSync(root, {recursive: true, force: true});
  }
});

test('iOS release CLI, Fastlane request, and Ruby test suite enforce canonical upstream for GitHub Draft', () => {
  const cli = readFileSync('scripts/release/cli.rb', 'utf8');
  assert(!cli.includes('fork for rehearsal'), 'cli.rb must not advertise fork rehearsal');
  assert(cli.includes('canonical upstream only'), 'cli.rb must advertise canonical upstream only for --repository');
  const releaseRb = readFileSync('fastlane/lib/release.rb', 'utf8');
  assert(releaseRb.includes("AegisRelease.require!(repository == REPOSITORY, 'GitHub Draft repository must be canonical upstream')"),
    'Fastlane Request must enforce canonical upstream for GitHub Draft repository');
  const cliTest = readFileSync('fastlane/tests/cli_test.rb', 'utf8');
  assert(cliTest.includes('test_draft_repository_rejects_fork_and_accepts_canonical_upstream'),
    'fastlane/tests/cli_test.rb must keep the CLI rejection test for fork GitHub Draft repository');
  const releaseTest = readFileSync('fastlane/tests/release_test.rb', 'utf8');
  assert(releaseTest.includes('test_github_draft_request_rejects_non_canonical_repository'),
    'fastlane/tests/release_test.rb must test AegisRelease::Request fork repository rejection directly');
});
