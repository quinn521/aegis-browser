#!/usr/bin/env node
import {appendFileSync, readFileSync} from 'node:fs';
import {pathToFileURL} from 'node:url';

const UPSTREAM = 'gcsagroup/aegis-browser';
const UPSTREAM_ID = '1348409663';
const FORK = 'quinn521/aegis-browser';
const FORK_ID = '1363949860';
const FORK_ACCESS_BRANCHES = new Set(['main', 'develop']);
const RUNNER_LABEL = /^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/u;
const CONTEXTS = new Map([
  ['delivery', {
    workflow: '.github/workflows/macos-delivery.yml',
    repositories: new Map([[UPSTREAM, UPSTREAM_ID]]),
    repositoryError: 'macOS delivery is limited to canonical upstream',
    branches: null,
    operation: null,
    requireRunner: false,
  }],
  ['access-test', {
    workflow: '.github/workflows/macos-delivery.yml',
    repositories: new Map([[FORK, FORK_ID]]),
    repositoryError: 'macOS fork access tests are limited to the designated fork',
    branches: FORK_ACCESS_BRANCHES,
    operation: 'Access tests',
    requireRunner: true,
  }],
]);

class OperatorError extends Error {}
function requireValue(value, message) { if (!value) throw new OperatorError(message); }
function validUser(user) {
  return user && Number.isSafeInteger(user.id) && user.id > 0 && typeof user.login === 'string' && /^[A-Za-z0-9[\]-]{1,100}$/u.test(user.login);
}
function sameUser(a, b) { return validUser(a) && validUser(b) && a.id === b.id && a.login.toLowerCase() === b.login.toLowerCase(); }
function positiveInteger(value) {
  requireValue(typeof value === 'string' && /^[1-9][0-9]{0,15}$/u.test(value) && Number.isSafeInteger(Number(value)), 'Invalid Actions run identity');
  return Number(value);
}
function repositoryName(repository) {
  requireValue(typeof repository === 'string' && repository.split('/').length === 2 && repository.split('/').every(part => /^[A-Za-z0-9_-][A-Za-z0-9_.-]{0,99}$/u.test(part) && !part.includes('..')), 'Invalid repository identity');
  return repository;
}
function resolveRunnerLabel(environment) {
  const label = environment.AEGIS_MACOS_RUNNER_LABEL || environment.AEGIS_IOS_RUNNER_LABEL || '';
  requireValue(typeof label === 'string' && RUNNER_LABEL.test(label),
    'Set a valid AEGIS_MACOS_RUNNER_LABEL or AEGIS_IOS_RUNNER_LABEL');
  return label;
}
function verifyDispatchEvent(environment, repository, pinned, expectedOperation) {
  const eventPath = environment.GITHUB_EVENT_PATH;
  if (!eventPath) return;
  let payload;
  try {
    // eslint-disable-next-line security/detect-non-literal-fs-filename -- Runner-supplied GITHUB_EVENT_PATH JSON payload.
    payload = JSON.parse(readFileSync(eventPath, 'utf8'));
  } catch {
    throw new OperatorError('Unable to read GitHub Actions event payload');
  }
  requireValue(
    payload?.repository?.full_name === repository && String(payload?.repository?.id) === pinned,
    'Actions event repository identity changed',
  );
  if (expectedOperation) {
    requireValue(payload?.inputs?.operation === expectedOperation,
      'macOS fork access tests only permit Access tests');
  }
}

async function readGithub(path, token) {
  const response = await globalThis.fetch('https://api.github.com' + path, {method: 'GET', redirect: 'error', signal: globalThis.AbortSignal.timeout(30000),
    headers: {Accept: 'application/vnd.github+json', 'X-GitHub-Api-Version': '2022-11-28', Authorization: `Bearer ${token}`}});
  requireValue(response.ok, 'Unable to verify GitHub Admin permissions');
  return response.json();
}
const repositoryApi = (repository, path, {token}) => readGithub('/repos/' + repositoryName(repository) + path, token);

async function administratorInventory(repository, token, api) {
  const users = [];
  const ids = new Set();
  for (let page = 1; page <= 20; page++) {
    const batch = await api(repository, `/collaborators?affiliation=all&permission=admin&per_page=100&page=${page}`, {token});
    requireValue(Array.isArray(batch) && batch.length <= 100, 'Invalid Admin permissions inventory');
    for (const user of batch) {
      requireValue(validUser(user) && user.permissions?.admin === true && !ids.has(user.id), 'Invalid or duplicate Admin permissions inventory');
      ids.add(user.id);
      users.push(user);
    }
    if (batch.length < 100) return users;
  }
  throw new OperatorError('Incomplete Admin permissions inventory pagination');
}

export async function requireMacosAdministrator({environment = process.env, api = repositoryApi, context = 'delivery'} = {}) {
  try {
    const policy = CONTEXTS.get(context);
    requireValue(policy, 'Unknown macOS operator context');
    const repository = environment.GITHUB_REPOSITORY || '';
    const token = environment.GH_TOKEN || environment.GITHUB_TOKEN;
    requireValue(policy.repositories.has(repository) && token, policy.repositoryError);
    requireValue(environment.GITHUB_EVENT_NAME === 'workflow_dispatch', 'macOS delivery only runs from a manual dispatch');
    if (policy.operation) {
      requireValue(environment.MACOS_OPERATION === policy.operation, 'macOS fork access tests only permit Access tests');
    }
    const runnerLabel = policy.requireRunner ? resolveRunnerLabel(environment) : null;
    const pinned = policy.repositories.get(repository);
    verifyDispatchEvent(environment, repository, pinned, policy.operation);
    const metadata = await api(repository, '', {token});
    requireValue(metadata?.full_name === repository && Number.isSafeInteger(metadata.id) && metadata.id > 0, 'Repository identity could not be verified');
    if (pinned) requireValue(String(metadata.id) === pinned, 'Canonical repository identity changed');
    requireValue(environment.GITHUB_ACTIONS === 'true' && String(metadata.id) === environment.GITHUB_REPOSITORY_ID, 'Runtime repository identity changed');
    const id = positiveInteger(environment.GITHUB_RUN_ID);
    const attempt = positiveInteger(environment.GITHUB_RUN_ATTEMPT);
    requireValue(/^[0-9a-f]{40}$/u.test(environment.GITHUB_SHA || ''), 'Full run source identity required');
    const run = await api(repository, `/actions/runs/${id}`, {token});
    requireValue(run?.id === id && run.run_attempt === attempt && run.head_sha === environment.GITHUB_SHA, 'Actions run/source/attempt identity changed');
    requireValue(run.repository?.full_name === repository && run.repository?.id === metadata.id &&
      run.path === policy.workflow && run.event === 'workflow_dispatch', 'Actions workflow context changed');
    requireValue(environment.GITHUB_REF === 'refs/heads/' + run.head_branch, 'Actions run/ref context changed');
    if (policy.branches) {
      requireValue(policy.branches.has(run.head_branch), 'macOS fork access tests are limited to main and develop');
    }
    requireValue(validUser(run.actor) && validUser(run.triggering_actor), 'Actions actor identity is incomplete');
    requireValue(run.actor.login === environment.GITHUB_ACTOR && String(run.actor.id) === environment.GITHUB_ACTOR_ID &&
      run.triggering_actor.login === environment.GITHUB_TRIGGERING_ACTOR, 'Actions original/triggering actor identity changed');
    const principals = [run.actor];
    if (!sameUser(run.actor, run.triggering_actor)) principals.push(run.triggering_actor);
    const admins = await administratorInventory(repository, token, api);
    requireValue(principals.every(user => admins.some(admin => sameUser(admin, user))), 'Repository Admin grant required for original actor and rerunner');
    const result = {authorized: true, context, repository, principals: principals.map(({id: userId, login}) => ({id: userId, login}))};
    if (runnerLabel) {
      result.runnerLabel = runnerLabel;
      result.runner = JSON.stringify(['self-hosted', 'macOS', 'ARM64', runnerLabel]);
    }
    return result;
  } catch (error) {
    if (error instanceof OperatorError) throw error;
    throw new OperatorError('Unable to verify repository Admin authorization');
  }
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  try {
    if (process.argv.length !== 4 || process.argv[2] !== '--context' || !CONTEXTS.has(process.argv[3])) {
      throw new OperatorError('Usage: macos-operator.mjs --context <delivery|access-test>');
    }
    const result = await requireMacosAdministrator({context: process.argv[3]});
    if (result.runner && process.env.GITHUB_OUTPUT) {
      // eslint-disable-next-line security/detect-non-literal-fs-filename -- Runner-supplied GITHUB_OUTPUT file.
      appendFileSync(process.env.GITHUB_OUTPUT, `runner_label=${result.runnerLabel}\nrunner=${result.runner}\n`);
    }
    console.log(JSON.stringify(result));
  } catch (error) {
    console.error(error.message);
    process.exitCode = 1;
  }
}
