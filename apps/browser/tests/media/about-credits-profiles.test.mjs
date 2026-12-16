// 非 official 构建默认只嵌入示例 chrome://credits；发行配置必须显式生成真实的许可页。
// 直接复用 scripts/licenses/third_party_notices.py 的 token 级解析器，避免多行表达式或条件块漂移。
import assert from 'node:assert/strict';
import {execFileSync} from 'node:child_process';
import {mkdtempSync, rmSync, writeFileSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import test from 'node:test';
import {fileURLToPath} from 'node:url';

const LICENSES_DIR = fileURLToPath(new URL('../../../../scripts/licenses', import.meta.url));
const PY_READER = [
  'import json, sys',
  'sys.path.insert(0, sys.argv[1])',
  'import third_party_notices as n',
  'print(json.dumps({k: n.read_gn_bool_state(sys.argv[2], k) for k in sys.argv[3:]}))',
].join('; ');

function readGnStates(filePath, names) {
  const stdout = execFileSync('python3', ['-B', '-c', PY_READER, LICENSES_DIR, filePath, ...names], {
    encoding: 'utf8',
  });
  return JSON.parse(stdout);
}

for (const profile of ['aegis-windows.gn', 'aegis-android.gn']) {
  test(`${profile} 为非 official 构建显式生成真实的 chrome://credits`, () => {
    const profilePath = fileURLToPath(new URL(`../../args/${profile}`, import.meta.url));
    assert.deepEqual(readGnStates(profilePath, ['is_official_build', 'generate_about_credits']), {
      is_official_build: false,
      generate_about_credits: true,
    });
  });
}

test('aegis-release.gn 依赖 official build 生成 chrome://credits，不得被显式关闭', () => {
  const profilePath = fileURLToPath(new URL('../../args/aegis-release.gn', import.meta.url));
  assert.deepEqual(readGnStates(profilePath, ['is_official_build', 'generate_about_credits']), {
    is_official_build: true,
    generate_about_credits: 'unset',
  });
});

test('跨行 GN 布尔表达式与换行赋值不会被误判为常量 true 或 unset', () => {
  const dir = mkdtempSync(join(tmpdir(), 'aegis-about-credits-'));
  try {
    const file = join(dir, 'args.gn');
    writeFileSync(file, 'generate_about_credits = true\n  && false\nis_official_build\n  = false\n', 'utf8');
    assert.deepEqual(readGnStates(file, ['generate_about_credits', 'is_official_build']), {
      generate_about_credits: 'unknown',
      is_official_build: false,
    });
  } finally {
    rmSync(dir, {recursive: true, force: true});
  }
});
