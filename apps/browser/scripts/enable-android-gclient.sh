#!/usr/bin/env bash
# 给现有 checkout 打开 Android 依赖。只应在 Linux 上跑，避免撑爆这台 Mac 的磁盘。
set -euo pipefail
explicit_chromium_root="${CHROMIUM_ROOT:-}"
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/common.sh"

if [[ "$(uname -s)" != "Linux" ]]; then
  echo "不要在 macOS 上给这份 checkout 加 target_os=android。"
  echo "会再拉数十 GB 依赖，且仍然编不出 APK。见 apps/browser/docs/android.md"
  exit 2
fi

if [[ -z "$explicit_chromium_root" || ! -f "$CHROMIUM_ROOT/.gclient" ||
      -L "$CHROMIUM_ROOT/.gclient" || -L "$CHROMIUM_ROOT/src" ]]; then
  echo "需要明确设置独立 Android CHROMIUM_ROOT，并使用实际的 .gclient 和 src 路径。" >&2
  exit 1
fi

CHROMIUM_ROOT="$(cd "$CHROMIUM_ROOT" && pwd -P)"
source_lock="$CHROMIUM_ROOT/.aegis-ci-lock"
sync_marker="$CHROMIUM_ROOT/.aegis-android-sync-architecture"
cancel_status=0
trap 'cancel_status=129' HUP
trap 'cancel_status=130' INT
trap 'cancel_status=143' TERM
if (trap '' HUP INT TERM; mkdir "$source_lock"); then
  trap 'rmdir "$source_lock"' EXIT
else
  if [[ "$cancel_status" != 0 ]]; then exit "$cancel_status"; fi
  echo "Another Chromium build or sync holds $source_lock." >&2
  exit 1
fi
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM
if [[ "$cancel_status" != 0 ]]; then exit "$cancel_status"; fi

# Linux 主机上 checkout_linux 仍为 true，会去拉 GTK 等桌面仓；Android APK 不需要。
# Android 同步由 x64 gclient 安装固定的工具包。
python3 - "$CHROMIUM_ROOT/.gclient" "$sync_marker" <<'PY'
from pathlib import Path
import sys
p = Path(sys.argv[1])
original = p.read_text()
text = original
# 旧键名无效：CIPD 实际名字带 :package
if '"src/third_party/gperf/cipd": None' in text and "gperf/linux-arm64" not in text:
    text = text.replace('      "src/third_party/gperf/cipd": None,\n', "")
if "target_os" not in text:
    text = text.rstrip() + '\n\ntarget_os = ["android"]\n'
wanted = {
    '"src/third_party/wayland-protocols/gtk": None',
    '"src/third_party/wayland-protocols/kde": None',
    '"src/third_party/gperf/cipd:infra/3pp/tools/gperf/linux-arm64": None',
    # 侧载 APK 不需要 CTS 包 / orderfile / mold；CIPD 经代理常 400。
    '"src/android_webview/tools/cts_archive/cipd:chromium/android_webview/tools/cts_archive": None',
    '"src/android_webview/tools/orderfiles/arm64:chromium/android_webview/tools/orderfiles/arm64": None',
    '"src/chrome/android/orderfiles/arm64:chromium/chrome/android/orderfiles/arm64": None',
    '"src/buildtools/third_party/mold/cipd:chromium/buildtools/third_party/mold/mold": None',
}
if '"custom_deps": {}' in text:
    text = text.replace(
        '"custom_deps": {}',
        '''"custom_deps": {
      "src/third_party/wayland-protocols/gtk": None,
      "src/third_party/wayland-protocols/kde": None,
      "src/third_party/gperf/cipd:infra/3pp/tools/gperf/linux-arm64": None,
      "src/android_webview/tools/cts_archive/cipd:chromium/android_webview/tools/cts_archive": None,
      "src/android_webview/tools/orderfiles/arm64:chromium/android_webview/tools/orderfiles/arm64": None,
      "src/chrome/android/orderfiles/arm64:chromium/chrome/android/orderfiles/arm64": None,
      "src/buildtools/third_party/mold/cipd:chromium/buildtools/third_party/mold/mold": None,
    }''',
        1,
    )
else:
    for item in wanted:
        if item not in text:
            text = text.replace(
                '"custom_deps": {',
                '"custom_deps": {\n      ' + item + ",",
                1,
            )
if text != original:
    Path(sys.argv[2]).unlink(missing_ok=True)
    p.write_text(text)
    print("已更新 .gclient")
else:
    print(".gclient 内容未变更")
if not all(item in text for item in wanted):
    print("当前 custom_deps 写法无法自动补齐，请按 Android 构建说明手工核对配置。", file=sys.stderr)
print(text)
PY

echo "下一步：保留独立 Android CHROMIUM_ROOT，执行 bash apps/browser/scripts/fetch-chromium.sh --android-sync"
echo "然后：执行 bash apps/browser/scripts/apply-patches.sh --android，再按 Android 构建说明继续。"
