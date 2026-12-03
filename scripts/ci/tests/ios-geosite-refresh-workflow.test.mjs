import assert from 'node:assert/strict';
import {spawnSync} from 'node:child_process';
import {copyFileSync, mkdtempSync, mkdirSync, readFileSync, rmSync, writeFileSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join, resolve} from 'node:path';
import {pathToFileURL} from 'node:url';
import test from 'node:test';
import {parse} from 'yaml';

const workflowPath = '.github/workflows/ios-geosite-refresh.yml';
const workflow = parse(readFileSync(workflowPath, 'utf8'));
const publisher = resolve('scripts/release/ios-geosite-publish.sh');
const upstream = 'gcsagroup/aegis-browser';
const fork = 'quinn521/aegis-browser';
const tag = '20261204000000';
const branch = 'feat/upstream-geosite-refresh-' + tag;
const ref = 'refs/heads/' + branch;
const expression = text => '$' + '{{ ' + text + ' }}';

function workspace(t) {
  const root = mkdtempSync(join(tmpdir(), 'geosite-workflow-'));
  t.after(() => rmSync(root, {recursive: true, force: true}));
  return root;
}

test('only upstream main refreshes on continuous three-day UTC cadence or by dispatch', t => {
  const {cadence, refresh} = workflow.jobs;
  assert.equal(cadence.if, expression("github.repository == 'gcsagroup/aegis-browser' && github.ref == 'refs/heads/main'"));
  assert.deepEqual(workflow.on, {schedule: [{cron: '23 4 * * *'}], workflow_dispatch: null});
  assert.deepEqual(workflow.permissions, {});
  assert.equal(refresh.needs, 'cadence');
  assert.equal(refresh.if, expression("needs.cadence.outputs.due == 'true'"));
  assert.deepEqual(refresh.permissions, {contents: 'read'});
  assert.equal(refresh.steps[0].with['persist-credentials'], false);
  assert.match(refresh.steps.find(step => step.id === 'refresh').run,
    /ios-refresh-geosite\.py[\s\S]*git diff --quiet[\s\S]*test_ios_geosite_release\.py[\s\S]*third_party_notices\.py check/u);

  const root = workspace(t);
  writeFileSync(join(root, 'date'), '#!/bin/sh\n[ "$*" = "-u +%s" ] || exit 1\nprintf "%s\\n" "$UTC_SECONDS"\n', {mode: 0o755});
  const output = join(root, 'output');
  const due = (date, event = 'schedule') => {
    writeFileSync(output, '');
    const result = spawnSync('bash', ['-e', '-c', cadence.steps[0].run], {
      encoding: 'utf8',
      env: {PATH: root + ':' + process.env.PATH, GITHUB_EVENT_NAME: event, GITHUB_OUTPUT: output,
        UTC_SECONDS: String(Date.parse(date + 'T04:23:00Z') / 1000)},
    });
    assert.equal(result.status, 0, result.stderr);
    return readFileSync(output, 'utf8') === 'due=true\n';
  };
  const dates = ['2028-02-26', '2028-02-27', '2028-02-28', '2028-02-29', '2028-03-01', '2028-03-02', '2028-03-03'];
  const days = dates.map(date => due(date));
  const dueDays = days.flatMap((value, index) => value ? [index] : []);
  assert(dueDays.some(index => index < 4) && dueDays.some(index => index >= 4));
  assert(dueDays.slice(1).every((index, i) => index - dueDays[i] === 3));
  assert.equal(due(dates[days.indexOf(false)], 'workflow_dispatch'), true);
});

test('publication splits credentials and can resume a verified fork branch without duplicating a PR', t => {
  const {steps} = workflow.jobs.refresh;
  assert.equal(steps.find(step => step.id === 'publication').env.GH_TOKEN, expression('github.token'));
  assert.equal(steps.find(step => step.run?.endsWith('.sh push')).env.GH_TOKEN, expression('secrets.AEGIS_GEOSITE_FORK_TOKEN'));
  assert.equal(steps.find(step => step.run?.endsWith('.sh open')).env.GH_TOKEN, expression('secrets.AEGIS_GEOSITE_PR_TOKEN'));

  const root = workspace(t);
  const source = join(root, 'source');
  const upstreamGit = join(root, 'upstream');
  const forkGit = join(root, 'fork');
  const output = join(root, 'output');
  const response = join(root, 'prs.json');
  const created = join(root, 'created.json');
  const env = {GIT_CONFIG_GLOBAL: '/dev/null', GIT_CONFIG_SYSTEM: '/dev/null',
    GIT_TERMINAL_PROMPT: '0', PATH: root + ':' + process.env.PATH};
  const git = (cwd, ...args) => {
    const result = spawnSync('git', args, {cwd, env, encoding: 'utf8'});
    assert.equal(result.status, 0, result.stderr);
    return result.stdout.trim();
  };
  const commit = (cwd, message) =>
    git(cwd, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.test', 'commit', '-m', message);
  git(root, 'init', '-b', 'main', source);
  mkdirSync(join(source, '.github/workflows'), {recursive: true});
  copyFileSync(workflowPath, join(source, workflowPath));
  writeFileSync(join(source, 'pins'), 'previous');
  git(source, 'add', '.');
  commit(source, 'base');
  const originalBase = git(source, 'rev-parse', 'HEAD');
  git(root, 'clone', '--bare', source, upstreamGit);
  git(root, 'clone', '--bare', source, forkGit);
  git(forkGit, 'update-ref', 'refs/heads/develop', originalBase);
  writeFileSync(response, '[[]]');
  writeFileSync(join(root, 'curl'), '#!/bin/sh\nprintf \'{"state":"%s"}\\n\' "$WORKFLOW_STATE"\n', {mode: 0o755});
  writeFileSync(join(root, 'gh'), [
    '#!/usr/bin/env python3',
    'import json, os, sys',
    'from pathlib import Path',
    'args = sys.argv[1:]',
    'assert args[:3] == ["api", "--hostname", "github.com"]',
    'args = args[3:]',
    'upstream, fork, branch = [os.environ[key] for key in ("UPSTREAM", "FORK", "BRANCH")]',
    'repo = dict(id=1, full_name=upstream)',
    'token = os.environ["GH_TOKEN"]',
    'if args[0] == "repos/" + fork:',
    '    assert token == "read-fixture"',
    '    parent = dict(repo, id=5) if os.getenv("BAD_FORK") else repo',
    '    print(json.dumps(dict(id=2, full_name=fork, owner=dict(login="quinn521"), fork=True, parent=parent, source=repo)))',
    'elif args[0].startswith("repos/" + fork + "/contents/"):',
    '    assert token == "read-fixture"',
    '    print(os.getenv("DEPLOYED_WORKFLOW", "legacy-workflow-blob"))',
    'elif "GET" in args:',
    '    assert token == "read-fixture"',
    '    assert args == ["--method", "GET", "--paginate", "--slurp", "repos/" + upstream + "/pulls",',
    '                    "-f", "base=main", "-f", "head=quinn521:" + branch, "-f", "state=all"]',
    '    print(Path(os.environ["PR_RESPONSE"]).read_text())',
    'else:',
    '    assert token == "pr-fixture"',
    '    assert args[:7] == ["--method", "POST", "repos/" + upstream + "/pulls",',
    '                        "-f", "base=main", "-f", "head=quinn521:" + branch]',
    '    assert "draft=false" in args and "maintainer_can_modify=false" in args',
    '    print(Path(os.environ["CREATED"]).read_text())',
    '',
  ].join('\n'), {mode: 0o755});

  function fresh(name) {
    const dir = join(root, name);
    git(root, 'clone', '--depth', '1', pathToFileURL(upstreamGit).href, dir);
    for (const [repo, local] of [[upstream, upstreamGit], [fork, forkGit]]) {
      git(dir, 'config', 'url.' + pathToFileURL(local).href + '.insteadOf', 'https://github.com/' + repo + '.git');
    }
    writeFileSync(join(dir, 'pins'), 'verified');
    return dir;
  }

  function run(cwd, operation, settings = {}) {
    writeFileSync(output, '');
    return spawnSync('bash', [publisher, operation], {cwd, encoding: 'utf8', env: {...env,
      GITHUB_REPOSITORY: upstream, GITHUB_REPOSITORY_ID: '1', GITHUB_REF: 'refs/heads/main',
      GITHUB_SHA: originalBase, TAG: tag, GITHUB_OUTPUT: output, PR_RESPONSE: response, CREATED: created,
      UPSTREAM: upstream, FORK: fork, BRANCH: branch,
      WORKFLOW_STATE: 'disabled_manually', GH_TOKEN: 'read-fixture', ...settings}});
  }

  const foreign = fresh('foreign');
  assert.match(run(foreign, 'prepare', {GITHUB_REPOSITORY: fork}).stderr, /restricted/u);
  assert.match(run(foreign, 'prepare', {BAD_FORK: 'true'}).stderr, /expected upstream fork/u);
  assert.match(run(fresh('legacy'), 'prepare', {WORKFLOW_STATE: 'active'}).stderr, /Disable the legacy/u);
  assert.equal(readFileSync(output, 'utf8'), '');

  const first = fresh('first');
  const prepared = run(first, 'prepare', {WORKFLOW_STATE: 'active',
    DEPLOYED_WORKFLOW: git(first, 'hash-object', workflowPath)});
  assert.equal(prepared.status, 0, prepared.stderr);
  const head = git(first, 'rev-parse', 'HEAD');
  assert.equal(readFileSync(output, 'utf8'), 'push=true\nopen=true\nhead=' + head + '\nfork_id=2\n');
  const pushEnv = {CANDIDATE: head, GH_TOKEN: 'fork-fixture', PR_TOKEN_CONFIGURED: 'true'};
  assert.match(run(first, 'push', {...pushEnv, GH_TOKEN: ''}).stderr, /AEGIS_GEOSITE_FORK_TOKEN/u);
  assert.match(run(first, 'push', {...pushEnv, PR_TOKEN_CONFIGURED: 'false'}).stderr, /AEGIS_GEOSITE_PR_TOKEN/u);
  assert.equal(git(forkGit, 'for-each-ref', '--format=%(refname)').includes(ref), false);
  git(forkGit, 'update-ref', ref, originalBase);
  const raced = run(first, 'push', pushEnv);
  assert.notEqual(raced.status, 0);
  assert.equal(git(forkGit, 'rev-parse', ref), originalBase);
  git(forkGit, 'update-ref', '-d', ref);
  const pushed = run(first, 'push', pushEnv);
  assert.equal(pushed.status, 0, pushed.stderr);
  assert.equal(git(upstreamGit, 'for-each-ref', '--format=%(refname)'), 'refs/heads/main');
  for (const name of ['main', 'develop']) {
    assert.equal(git(forkGit, 'rev-parse', 'refs/heads/' + name), originalBase);
  }

  // Recover from a successful push followed by a failed PR creation and an unrelated main change.
  git(source, 'remote', 'add', 'local-upstream', upstreamGit);
  writeFileSync(join(source, 'unrelated'), 'upstream');
  git(source, 'add', 'unrelated');
  commit(source, 'advance main');
  const newBase = git(source, 'rev-parse', 'HEAD');
  git(source, 'push', 'local-upstream', 'main');
  assert.match(run(first, 'push', pushEnv).stderr, /main advanced/u);
  const retry = fresh('retry');
  const retried = run(retry, 'prepare', {GITHUB_SHA: newBase});
  assert.equal(retried.status, 0, retried.stderr);
  assert.equal(readFileSync(output, 'utf8'), 'open=true\nhead=' + head + '\nfork_id=2\n');

  const url = 'https://github.com/' + upstream + '/pull/123';
  const pr = {html_url: url, state: 'open', draft: false, merged_at: null,
    head: {sha: head, ref: branch, label: 'quinn521:' + branch, repo: {id: 2, full_name: fork, owner: {login: 'quinn521'}}},
    base: {ref: 'main', repo: {id: 1, full_name: upstream}}};
  writeFileSync(created, JSON.stringify(pr));
  const openEnv = {GITHUB_SHA: newBase, CANDIDATE: head, FORK_ID: '2', GH_TOKEN: 'pr-fixture'};
  assert.match(run(retry, 'open', {...openEnv, GH_TOKEN: ''}).stderr, /AEGIS_GEOSITE_PR_TOKEN/u);
  const opened = run(retry, 'open', openEnv);
  assert.equal(opened.status, 0, opened.stderr);
  assert.equal(opened.stdout.trim(), url);

  for (const [name, changed, expected] of [
    ['open', pr, /already has a verified PR/u],
    ['merged', {...pr, state: 'closed', merged_at: '2026-12-04'}, /already merged/u],
    ['closed', {...pr, state: 'closed'}, /Reopen/u],
    ['wrong-repo', {...pr, head: {...pr.head, repo: {...pr.head.repo, id: 3}}}, /expected repositories/u],
    ['wrong-sha', {...pr, head: {...pr.head, sha: newBase}}, /no longer matches/u],
  ]) {
    writeFileSync(response, JSON.stringify([[changed]]));
    const result = run(fresh(name), 'prepare', {GITHUB_SHA: newBase});
    assert.match(result.stdout + result.stderr, expected);
    assert.equal(result.status, ['open', 'merged'].includes(name) ? 0 : 1);
    assert.equal(readFileSync(output, 'utf8'), '');
  }

  writeFileSync(response, '[[]]');
  git(forkGit, 'fetch', upstreamGit, 'refs/heads/main');
  git(forkGit, 'update-ref', ref, newBase);
  const mismatch = run(fresh('wrong-tree'), 'prepare', {GITHUB_SHA: newBase});
  assert.equal(mismatch.status, 1);
  assert.match(mismatch.stderr, /would not produce the verified tree/u);
  assert.equal(readFileSync(output, 'utf8'), '');
});
