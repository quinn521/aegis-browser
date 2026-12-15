// 非 official 构建默认只嵌入示例 chrome://credits；发行配置必须显式生成真实的许可页。
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';

function setting(profile, name) {
  const source = readFileSync(new URL(`../../args/${profile}`, import.meta.url), 'utf8');
  return [...source.matchAll(new RegExp(`^\\s*${name}\\s*=\\s*([^#\\r\\n]+)`, 'gm'))].map(([, value]) => value.trim());
}

for (const profile of ['aegis-windows.gn', 'aegis-android.gn']) {
  test(`${profile} 为非 official 构建显式生成真实的 chrome://credits`, () => {
    assert.deepEqual(setting(profile, 'is_official_build'), ['false']);
    assert.deepEqual(setting(profile, 'generate_about_credits'), ['true']);
  });
}

test('aegis-release.gn 依赖 official build 生成 chrome://credits，不得被显式关闭', () => {
  assert.deepEqual(setting('aegis-release.gn', 'is_official_build'), ['true']);
  assert.deepEqual(setting('aegis-release.gn', 'generate_about_credits'), []);
});
