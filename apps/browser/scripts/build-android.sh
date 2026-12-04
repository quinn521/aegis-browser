#!/usr/bin/env bash
# 在 Linux 上编 chrome_public_apk。macOS 会立刻退出并说明原因。
set -euo pipefail
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/common.sh"

ARGS_FILE="$ROOT_DIR/args/aegis-android.gn"

bundle_profile=""
if [[ "$#" -ne 0 ]]; then
  if [[ "$#" != 2 || "$1" != --app-bundle || ! "$2" =~ ^(alpha|beta|release)$ ]]; then
    echo "Usage: build-android.sh [--app-bundle alpha|beta|release]" >&2
    exit 2
  fi
  bundle_profile="$2"
fi

need_gb="${AEGIS_ANDROID_MIN_FREE_GB:-80}"

fail_host() {
  cat <<EOF
无法在本机编 Android APK。

Chromium $VERSION_PIN 写明：Building the Android client on Windows or Mac is not supported.

这台 Mac 可以当工作机，编译需要使用现有受支持的 x86-64 Linux 环境。
磁盘建议至少空余 ${need_gb}GB（Android 依赖 + out/AegisAndroid）。

下一步见 apps/browser/docs/android.md
EOF
  exit 2
}

VERSION_PIN="$(read_pinned_value "$VERSION_FILE")"

if [[ "$(uname -s)" != "Linux" ]]; then
  fail_host
fi

host_arch="$(uname -m)"
if [[ "$host_arch" != x86_64 ]]; then
  if [[ "$host_arch" == aarch64 && "${AEGIS_ANDROID_ALLOW_ARM64_HOST:-}" == "1" ]]; then
    echo "Experimental Linux ARM64 host; pinned x86-64 tools require working emulation." >&2
  elif [[ -z "$bundle_profile" || ! "$host_arch" =~ ^(aarch64|arm64)$ || "${AEGIS_ANDROID_EXPERIMENTAL_ARM64:-}" != true ]]; then
    echo "Android 构建宿主必须为 x86-64 Linux；不自动改用旧版 QEMU 构建路径。" >&2
    echo "本地 ARM64（如 colima）需显式设置 AEGIS_ANDROID_ALLOW_ARM64_HOST=1。" >&2
    exit 2
  fi
fi

# Bind all later tool arguments to the same physical site as the lock.
requested_root="$CHROMIUM_ROOT"
CHROMIUM_ROOT="$(cd -P -- "$requested_root" && pwd -P)"
SRC="$CHROMIUM_ROOT/src"
OUT="${OUT_DIR:-$SRC/out/AegisAndroid}"
if [[ "$OUT" == "$requested_root/src/out/"* ]]; then
  OUT="$SRC/out/${OUT#"$requested_root/src/out/"}"
fi
# APK receipts and delivery handoffs require outputs without group or other write access.
umask "$(printf '%04o' "$(( $(umask) | 0022 ))")"
if [[ -z "$bundle_profile" ]]; then
  python3 -ISB - "$SRC" "$OUT" <<'PY'
from pathlib import Path
import re
import sys
source, output = map(Path, sys.argv[1:])
if (output.parent != source / 'out' or output.resolve() != output
        or not re.fullmatch('[A-Za-z0-9][A-Za-z0-9._-]{0,63}', output.name)
        or '..' in output.name or output.name.startswith('AegisAndroidDelivery-')
        or output.name.lower() == 'aegisandroidcandidate'):
    raise SystemExit('APK OUT_DIR must be a safe physical direct child of src/out; choose e.g. AegisAndroid-2')
PY
fi
# Keep the registered src stable through GN, Ninja and output verification.
check_private_android_inputs() {
  python3 -ISB - "$ROOT_DIR/scripts/ci" "$AEGIS_ANDROID_PRIVATE_JOB" "$SRC" "$private_profile" <<'PY'
from pathlib import Path
import sys
sys.path.insert(0, sys.argv[1])
from android_build_snapshot import check_snapshot_lease
check_snapshot_lease(Path(sys.argv[2]), Path(sys.argv[3]), 8, require_inputs=True, profile=sys.argv[4], exclusive=True)
PY
}
source_args=()
if [[ -n "${AEGIS_ANDROID_PRIVATE_JOB:-}" ]]; then
  private_profile=apk
  if [[ -n "$bundle_profile" ]]; then private_profile=aab; fi
  check_private_android_inputs
  source_args+=(--private-context "$AEGIS_ANDROID_PRIVATE_JOB/origin.json")
else
  expected_identity=null
  if [[ -z "$bundle_profile" ]]; then
    expected_identity="$(android_apk_receipt site-identity "$SRC")"
    lock_chromium_cipd_site exclusive false android "$SRC" "$expected_identity"
  else
    lock_chromium_cipd_site exclusive false
  fi
  input_mode="$(python3 -ISB - "$ROOT_DIR/scripts/ci" "$CHROMIUM_ROOT" "$SRC" "$expected_identity" <<'PY'
from pathlib import Path
import sys
sys.path.insert(0, sys.argv[1])
from android_cipd import android_build_uses_private_inputs
from android_build_snapshot import preflight_private_build
expected_identity = None
if sys.argv[4] != 'null':
    from android_apk import decode_site_identity
    expected_identity = decode_site_identity(sys.argv[4])
if android_build_uses_private_inputs(Path(sys.argv[2]), Path(sys.argv[3]), descriptor=8,
                                     expected_identity=expected_identity):
    preflight_private_build()
    print('private')
else:
    print('local')
PY
)"
  case "$input_mode" in
    private)
      : "${AEGIS_ANDROID_PRIVATE_BUILD_ROOT:?Set a build-owned private Android snapshot directory}"
      exec python3 "$ROOT_DIR/scripts/ci/android_build_snapshot.py" \
        --site "$CHROMIUM_ROOT" --output "$OUT" --parent "$AEGIS_ANDROID_PRIVATE_BUILD_ROOT" \
        -- bash "$ROOT_DIR/scripts/build-android.sh" "$@"
      ;;
    local) ;;
    *) exit 1 ;;
  esac
fi
# Select the authenticated snapshot tools even when the caller inherited a
# depot_tools override from another checkout.
export CHROMIUM_BUILDTOOLS_PATH="$SRC/buildtools"
GN="$SRC/buildtools/linux64/gn"
free_gb="$(df -Pk "$CHROMIUM_ROOT" 2>/dev/null | awk 'NR==2 {print int($4/1024/1024)}')"
if [[ -n "$free_gb" && "$free_gb" -lt "$need_gb" ]]; then
  echo "磁盘只剩 ${free_gb}GB，Android 构建需要约 ${need_gb}GB。先腾空间。"
  exit 2
fi

if [[ ! -d "$SRC" || -L "$SRC" ]]; then
  echo "Chromium src missing — 在 Linux 上先跑 fetch，并给 .gclient 加上 target_os = ['android']"
  exit 1
fi

if ! grep -q "android" "$CHROMIUM_ROOT/.gclient" 2>/dev/null; then
  echo ".gclient 没有 target_os android。先："
  echo "  bash $ROOT_DIR/scripts/enable-android-gclient.sh"
  echo "  pnpm --filter @gcsa-aegis/browser sync"
  exit 1
fi

# 旧实现会先覆盖 overlay，再直接复用旧 build.ninja，可能把 151 缓存
# 和 153 产品输入混在一起。构建只接受已完成迁移且可重放的干净源码。
if [[ -n "$bundle_profile" || -n "${AEGIS_ANDROID_PRIVATE_JOB:-}" ]]; then
  python3 "$ROOT_DIR/scripts/verify-build-source.py" --source "$SRC" --platform android \
    ${source_args[@]+"${source_args[@]}"}
else
  verified_source="$(PYTHONDONTWRITEBYTECODE=1 GIT_NO_LAZY_FETCH=1 python3 \
    "$ROOT_DIR/scripts/verify-build-source.py" --source "$SRC" --platform android)"
  printf '%s\n' "$verified_source"
fi
if [[ -n "$bundle_profile" ]]; then
  if [[ ! "${GITHUB_RUN_ID:-}" =~ ^[1-9][0-9]{0,15}$ || "${GITHUB_RUN_ATTEMPT:-}" != 1 ||
        ! "${GITHUB_SHA:-}" =~ ^[0-9a-f]{40}$ ||
        "$OUT" != "$SRC/out/AegisAndroidDelivery-$GITHUB_RUN_ID-1" ||
        -L "$SRC/out" || -e "$OUT" || -L "$OUT" ]]; then
    echo "Android App Bundle requires a new output directory for this producer run." >&2
    exit 1
  fi
  ensure_depot_tools_on_path
  cd "$SRC"
  mkdir -p out
  mkdir "$OUT"
  printf '%s\n%s\n' "$GITHUB_RUN_ID" "$GITHUB_SHA" > "$OUT/.aegis-build-owner"
  args="$(cat "$ARGS_FILE")"
  if [[ ! "${AEGIS_ANDROID_VERSION_NAME:-}" =~ ^(0|[1-9][0-9]*)(\.(0|[1-9][0-9]*)){2}$ ||
        ! "${AEGIS_ANDROID_VERSION_CODE:-}" =~ ^[1-9][0-9]*$ ]]; then
    echo "Android App Bundle requires committed versionName and versionCode." >&2
    exit 1
  fi
  args="$(sed -E "s/^android_override_version_name = .*/android_override_version_name = \"$AEGIS_ANDROID_VERSION_NAME\"/;
    s/^android_override_version_code = .*/android_override_version_code = \"$AEGIS_ANDROID_VERSION_CODE\"/" <<< "$args")"
  if [[ "$bundle_profile" == release ]]; then
    args="$(sed -E 's/^symbol_level = [0-9]+$/symbol_level = 1/' <<< "$args")"
    if ! grep -qx 'symbol_level = 1' <<< "$args"; then
      echo "Android Release requires effective native symbol generation." >&2
      exit 1
    fi
  fi
  args="$(printf '%s\n%s' "$args" 'debuggable_apks = false')"
  if [[ "$host_arch" =~ ^(aarch64|arm64)$ && "${AEGIS_ANDROID_EXPERIMENTAL_ARM64:-}" == true ]]; then
    # The pinned Linux Rust and Clang host tools are x86-64 binaries. Keep
    # their generated host targets x86-64 while Android remains arm64.
    args="$(printf '%s\n%s' "$args" 'host_cpu = "x64"')"
  fi
  configure_delivery_ccache
  "$GN" gen "$OUT" --args="$args"
  autoninja -C "$OUT" chrome_public_bundle
  if [[ -z "${AEGIS_ANDROID_PRIVATE_JOB:-}" ]]; then
    python3 "$ROOT_DIR/scripts/verify-build-source.py" --source "$SRC" --platform android
  fi
  exit 0
fi
ensure_depot_tools_on_path

cd "$SRC"
if [[ -z "${AEGIS_ANDROID_PRIVATE_JOB:-}" ]]; then
  # Replace any retained candidate graph from the old shared output before Ninja.
  android_apk_receipt begin "$SRC" "$OUT" --verified-source "$verified_source"
  echo "Generating $OUT with aegis-android.gn…"
  "$GN" gen "$OUT" --args="$(cat "$ARGS_FILE")"
elif [[ -f "$OUT/build.ninja" ]]; then
  if ! gn_args_match "$ARGS_FILE" "$OUT/args.gn"; then
    echo "已有 Android 构建参数与当前配置不同；请先核对并重新生成，禁止沿用旧构建图。" >&2
    exit 1
  fi
else
  echo "Generating $OUT with aegis-android.gn…"
  "$GN" gen "$OUT" --args="$(cat "$ARGS_FILE")"
fi

echo "Building chrome_public_apk at $OUT…"
autoninja -C "$OUT" chrome_public_apk
if [[ -z "${AEGIS_ANDROID_PRIVATE_JOB:-}" ]]; then
  gn_args_match "$ARGS_FILE" "$OUT/args.gn" || {
    echo 'Android APK build args changed or differ from the product template.' >&2
    exit 1
  }
  android_apk_receipt seal "$SRC" "$OUT"
fi
echo "APK: $OUT/apks/ChromePublic.apk"
ls -lh "$OUT/apks/ChromePublic.apk"
