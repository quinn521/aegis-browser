// 核对各产品实际使用的 GN 模板，避免只在某一个平台修复 MP4 播放或遗漏开源许可生成。
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';

function readGnSettings(profile, keys) {
  const source = readFileSync(new URL(`../../args/${profile}`, import.meta.url), 'utf8');
  const pattern = new RegExp(`^\\s*(${keys.join('|')})\\s*=\\s*([^#\\r\\n]+)`, 'gm');
  return [...source.matchAll(pattern)]
    .map(([, key, value]) => [key, value.trim()])
    .sort(([a], [b]) => a.localeCompare(b));
}

for (const profile of ['aegis.gn', 'aegis-release.gn', 'aegis-android.gn', 'aegis-windows.gn']) {
  test(`${profile} 为网页播放器同时启用 H.264/AAC 格式与解码器`, () => {
    // 每个开关都应有唯一的明确取值，后续的重复赋值也可能使能力探测与解码不一致。
    const settings = readGnSettings(profile, ['proprietary_codecs', 'ffmpeg_branding']);
    assert.deepEqual(settings, [['ffmpeg_branding', '"Chrome"'], ['proprietary_codecs', 'true']]);
  });
}

test('aegis-windows.gn 启用独立 ffmpeg.dll 并生成真实的 chrome://credits', () => {
  const settings = readGnSettings('aegis-windows.gn', ['is_component_ffmpeg', 'generate_about_credits']);
  assert.deepEqual(settings, [
    ['generate_about_credits', 'true'],
    ['is_component_ffmpeg', 'true'],
  ]);
});

test('aegis-android.gn 保持单库静态 FFmpeg 并生成真实的 chrome://credits', () => {
  const settings = readGnSettings('aegis-android.gn', ['is_component_ffmpeg', 'generate_about_credits']);
  assert.deepEqual(settings, [['generate_about_credits', 'true']]);
});

test('aegis-release.gn 保持 official build 信用页生成且不拆出未打包的 libffmpeg.dylib', () => {
  const settings = readGnSettings('aegis-release.gn', ['is_component_ffmpeg', 'is_official_build']);
  assert.deepEqual(settings, [['is_official_build', 'true']]);
});
