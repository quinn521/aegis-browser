import assert from 'node:assert/strict';
import {mkdtempSync, rmSync, writeFileSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import test from 'node:test';

const repository = 'gcsagroup/aegis-browser';
const fork = 'quinn521/aegis-browser';
const sha = 'a'.repeat(40);
const original = {id: 7, login: 'original', type: 'User'};
const rerunner = {id: 8, login: 'rerunner', type: 'User'};
const nonAdmin = {id: 9, login: 'non-admin', type: 'User'};
const bot = {id: 50, login: 'aegis-delivery[bot]', type: 'Bot'};
const environment = {GH_TOKEN: 'fixture-token', GITHUB_ACTIONS: 'true', GITHUB_REPOSITORY: repository,
  GITHUB_REPOSITORY_ID: '1348409663', GITHUB_RUN_ID: '200', GITHUB_RUN_ATTEMPT: '1', GITHUB_SHA: sha,
  GITHUB_EVENT_NAME: 'workflow_dispatch', GITHUB_REF: 'refs/heads/main', GITHUB_ACTOR: original.login,
  GITHUB_ACTOR_ID: String(original.id), GITHUB_TRIGGERING_ACTOR: original.login};
const load = () => import('../macos-operator.mjs');
const admin = user => ({...user, permissions: {admin: true}});

function deliveryFixture({
  repo = repository,
  repoId = 1348409663,
  actor = original,
  trigger = original,
  admins = [admin(original)],
  runChanges = {},
  ref = 'refs/heads/main',
  branch = 'main',
  extraEnv = {},
} = {}) {
  const env = {
    ...environment,
    GITHUB_REPOSITORY: repo,
    GITHUB_REPOSITORY_ID: String(repoId),
    GITHUB_REF: ref,
    GITHUB_ACTOR: actor.login,
    GITHUB_ACTOR_ID: String(actor.id),
    GITHUB_TRIGGERING_ACTOR: trigger.login,
    ...extraEnv,
  };
  const run = {
    id: 200,
    run_attempt: 1,
    head_sha: sha,
    head_branch: branch,
    event: 'workflow_dispatch',
    path: '.github/workflows/macos-delivery.yml',
    repository: {full_name: repo, id: repoId},
    actor,
    triggering_actor: trigger,
    ...runChanges,
  };
  const api = async (name, path) => {
    assert.equal(name, repo);
    if (path === '') return {id: repoId, full_name: repo};
    if (path === '/actions/runs/200') return run;
    if (path.startsWith('/collaborators?')) return admins;
    throw new Error('Unexpected '+path);
  };
  return {environment: env, api};
}

function forkAccessFixture(overrides = {}) {
  return deliveryFixture({
    repo: fork,
    repoId: 1363949860,
    ref: 'refs/heads/develop',
    branch: 'develop',
    extraEnv: {
      MACOS_OPERATION: 'Access tests',
      AEGIS_IOS_RUNNER_LABEL: 'aegis-fork-ios',
      ...overrides.extraEnv,
    },
    ...overrides,
  });
}

test('manual delivery accepts an Admin only on canonical upstream and rejects the fork', async () => {
  const {requireMacosAdministrator} = await load();
  assert.equal((await requireMacosAdministrator(deliveryFixture())).authorized, true);
  assert.equal((await requireMacosAdministrator(deliveryFixture({ref: 'refs/heads/develop', branch: 'develop'}))).authorized, true);
  await assert.rejects(requireMacosAdministrator(deliveryFixture({repo: fork, repoId: 1363949860})), /canonical upstream/u);
});

test('manual delivery rejects a Bot actor, another workflow, and a non-admin', async () => {
  const {requireMacosAdministrator} = await load();
  await assert.rejects(requireMacosAdministrator(deliveryFixture({actor: bot, trigger: bot})), /Admin|grant/u);
  await assert.rejects(requireMacosAdministrator(deliveryFixture({runChanges: {path: '.github/workflows/macos-delivery-bot.yml'}})), /workflow|context/u);
  await assert.rejects(requireMacosAdministrator(deliveryFixture({admins: []})), /Admin|grant/u);
  await assert.rejects(requireMacosAdministrator({context: 'unknown', ...deliveryFixture()}), /Unknown/u);
});

test('fork access-test context accepts designated fork Admins on main/develop for Access tests and resolves runner label', async () => {
  const {requireMacosAdministrator} = await load();
  const root = mkdtempSync(join(tmpdir(), 'aegis-macos-op-'));
  try {
    const eventPath = join(root, 'event.json');
    writeFileSync(eventPath, JSON.stringify({
      repository: {id: 1363949860, full_name: fork},
      inputs: {operation: 'Access tests'},
    }));
    const developResult = await requireMacosAdministrator({
      context: 'access-test',
      ...forkAccessFixture({
        actor: original,
        trigger: rerunner,
        admins: [admin(original), admin(rerunner)],
        extraEnv: {MACOS_OPERATION: 'Access tests', AEGIS_IOS_RUNNER_LABEL: 'aegis-fork-ios', GITHUB_EVENT_PATH: eventPath},
      }),
    });
    assert.equal(developResult.authorized, true);
    assert.equal(developResult.runnerLabel, 'aegis-fork-ios');
    assert.equal(developResult.runner, JSON.stringify(['self-hosted', 'macOS', 'ARM64', 'aegis-fork-ios']));
    assert.equal(developResult.principals.length, 2);

    const mainResult = await requireMacosAdministrator({
      context: 'access-test',
      ...forkAccessFixture({
        ref: 'refs/heads/main',
        branch: 'main',
        extraEnv: {
          MACOS_OPERATION: 'Access tests',
          AEGIS_MACOS_RUNNER_LABEL: 'aegis-fork-mac',
          AEGIS_IOS_RUNNER_LABEL: 'aegis-fork-ios',
          GITHUB_EVENT_PATH: eventPath,
        },
      }),
    });
    assert.equal(mainResult.runnerLabel, 'aegis-fork-mac');
    assert.equal(mainResult.runner, JSON.stringify(['self-hosted', 'macOS', 'ARM64', 'aegis-fork-mac']));
  } finally {
    rmSync(root, {recursive: true, force: true});
  }
});

test('fork access-test context rejects non-admin rerunner, upstream repo, wrong repo ID, non-main/develop refs, packaging ops, and invalid runners', async () => {
  const {requireMacosAdministrator} = await load();
  await assert.rejects(
    requireMacosAdministrator({context: 'access-test', ...forkAccessFixture({actor: original, trigger: nonAdmin})}),
    /Admin|grant/u,
  );
  await assert.rejects(
    requireMacosAdministrator({context: 'access-test', ...forkAccessFixture({actor: nonAdmin, trigger: original})}),
    /Admin|grant/u,
  );
  await assert.rejects(
    requireMacosAdministrator({context: 'access-test', ...forkAccessFixture({actor: bot, trigger: bot})}),
    /Admin|grant/u,
  );
  await assert.rejects(
    requireMacosAdministrator({context: 'access-test', ...forkAccessFixture({repo: repository, repoId: 1348409663})}),
    /designated fork/u,
  );
  await assert.rejects(
    requireMacosAdministrator({context: 'access-test', ...forkAccessFixture({repoId: 999999999})}),
    /repository identity/iu,
  );
  await assert.rejects(
    requireMacosAdministrator({
      context: 'access-test',
      ...forkAccessFixture({runChanges: {repository: {full_name: fork, id: 999999999}}}),
    }),
    /workflow context/u,
  );
  for (const branch of ['feature/test', 'promote/ios-access-closed-loop-2cd7']) {
    await assert.rejects(
      requireMacosAdministrator({
        context: 'access-test',
        ...forkAccessFixture({ref: `refs/heads/${branch}`, branch}),
      }),
      /main and develop/u,
    );
  }
  for (const operation of ['', 'Package DMG', 'Internal DMG', 'Rebuild DMG']) {
    await assert.rejects(
      requireMacosAdministrator({
        context: 'access-test',
        ...forkAccessFixture({extraEnv: {MACOS_OPERATION: operation, AEGIS_IOS_RUNNER_LABEL: 'aegis-fork-ios'}}),
      }),
      /Access tests/u,
    );
  }
  for (const runnerEnv of [
    {AEGIS_MACOS_RUNNER_LABEL: '', AEGIS_IOS_RUNNER_LABEL: ''},
    {AEGIS_MACOS_RUNNER_LABEL: '../invalid', AEGIS_IOS_RUNNER_LABEL: 'aegis-fork-ios'},
    {AEGIS_MACOS_RUNNER_LABEL: '', AEGIS_IOS_RUNNER_LABEL: 'bad label'},
  ]) {
    await assert.rejects(
      requireMacosAdministrator({
        context: 'access-test',
        ...forkAccessFixture({extraEnv: {MACOS_OPERATION: 'Access tests', ...runnerEnv}}),
      }),
      /RUNNER_LABEL/u,
    );
  }
  const root = mkdtempSync(join(tmpdir(), 'aegis-macos-op-bad-'));
  try {
    const tamperedEvent = join(root, 'tampered.json');
    writeFileSync(tamperedEvent, JSON.stringify({
      repository: {id: 1363949860, full_name: fork},
      inputs: {operation: 'Package DMG'},
    }));
    await assert.rejects(
      requireMacosAdministrator({
        context: 'access-test',
        ...forkAccessFixture({
          extraEnv: {MACOS_OPERATION: 'Access tests', AEGIS_IOS_RUNNER_LABEL: 'aegis-fork-ios', GITHUB_EVENT_PATH: tamperedEvent},
        }),
      }),
      /Access tests/u,
    );
    const wrongRepoEvent = join(root, 'wrong-repo.json');
    writeFileSync(wrongRepoEvent, JSON.stringify({
      repository: {id: 1348409663, full_name: repository},
      inputs: {operation: 'Access tests'},
    }));
    await assert.rejects(
      requireMacosAdministrator({
        context: 'access-test',
        ...forkAccessFixture({
          extraEnv: {MACOS_OPERATION: 'Access tests', AEGIS_IOS_RUNNER_LABEL: 'aegis-fork-ios', GITHUB_EVENT_PATH: wrongRepoEvent},
        }),
      }),
      /event repository identity/iu,
    );
  } finally {
    rmSync(root, {recursive: true, force: true});
  }
});
