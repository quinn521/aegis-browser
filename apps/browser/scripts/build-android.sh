#!/usr/bin/env bash
# 在 Linux 上编 chrome_public_apk。macOS 会立刻退出并说明原因。
set -euo pipefail
export PYTHONDONTWRITEBYTECODE=1
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/common.sh"
source "$ROOT_DIR/scripts/android-build-profile.sh"

SRC="$CHROMIUM_ROOT/src"
OUT="${OUT_DIR:-$SRC/out/AegisAndroid}"
ARGS_FILE="$ROOT_DIR/args/aegis-android.gn"

bundle_profile=""
internal_profile=""
if [[ "$#" -ne 0 ]]; then
  if [[ "$#" == 2 && "$1" == --app-bundle && "$2" =~ ^(alpha|beta|release)$ ]]; then
    bundle_profile="$2"
  elif [[ "$#" == 2 && "$1" == --internal-access-options && "$2" =~ ^(alpha|debug)$ ]]; then
    internal_profile="$2"
  else
    echo "Usage: build-android.sh [--app-bundle alpha|beta|release | --internal-access-options alpha|debug]" >&2
    exit 2
  fi
fi

host_arch="$(uname -m)"
product_sha="$(git -C "$REPO_ROOT" rev-parse --verify HEAD 2>/dev/null || true)"
if [[ -z "$internal_profile" ]]; then
  aegis_android_gn_args "$ARGS_FILE" default "$host_arch" >/dev/null
fi

need_gb="${AEGIS_ANDROID_MIN_FREE_GB:-80}"

fail_host() {
  cat <<EOF
无法在本机编 Android APK。

Chromium $VERSION_PIN 写明：Building the Android client on Windows or Mac is not supported.

请在 aegis-android-linux-arm64 上通过 QEMU 运行固定版本的 Linux x86-64 工具链，或使用原生 x86-64 Linux。
磁盘建议至少空余 ${need_gb}GB（Android 依赖 + out/AegisAndroid）。

下一步见 apps/browser/docs/android.md
EOF
  exit 2
}

VERSION_PIN="$(read_pinned_value "$VERSION_FILE")"

if [[ "$(uname -s)" != "Linux" ]]; then
  fail_host
fi

case "$host_arch" in
  x86_64) ;;
  aarch64|arm64)
    if [[ "${AEGIS_ANDROID_ALLOW_ARM64_HOST:-}" != 1 &&
          ( -z "$bundle_profile" || "${AEGIS_ANDROID_EXPERIMENTAL_ARM64:-}" != true ) ]]; then
      echo "Linux ARM64 APK builds require QEMU and AEGIS_ANDROID_ALLOW_ARM64_HOST=1." >&2
      exit 2
    fi
    echo "Linux ARM64 build host using the pinned Linux x86-64 toolchain via QEMU." >&2
    ;;
  *)
    echo "Android builds require Linux ARM64 with QEMU or native x86-64 Linux." >&2
    exit 2
    ;;
esac

free_gb="$(df -Pk "$CHROMIUM_ROOT" 2>/dev/null | awk 'NR==2 {print int($4/1024/1024)}')"
if [[ -n "$free_gb" && "$free_gb" -lt "$need_gb" ]]; then
  echo "磁盘只剩 ${free_gb}GB，Android 构建需要约 ${need_gb}GB。先腾空间。"
  exit 2
fi

if [[ ! -d "$SRC" ]]; then
  echo "Chromium src missing — 在 Linux 上先跑 fetch，并给 .gclient 加上 target_os = ['android']"
  exit 1
fi

if ! grep -q "android" "$CHROMIUM_ROOT/.gclient" 2>/dev/null; then
  echo ".gclient 没有 target_os android。先："
  echo "  bash $ROOT_DIR/scripts/enable-android-gclient.sh"
  echo "  pnpm --filter @gcsa-aegis/browser sync"
  exit 1
fi

# The dedicated candidate job uses this same source-level lock.
shared_lock="$(cd -P "$SRC/.." && pwd -P)/.aegis-ci-lock"
apk_history=""
apk_started=0
apk_committed=0
ninja_starting=0
ninja_worker=""
cancel_requested=0
cleanup_android_build() {
  local rc=$?
  trap - EXIT
  trap '' INT TERM
  set +e
  if [[ -n "$apk_history" ]]; then
    if [[ "$apk_committed" == 0 ]]; then
      if [[ "$apk_started" == 1 && ( -e "$OUT" || -L "$OUT" ) ]]; then
        mv "$OUT" "$apk_history/failed"
      fi
      if [[ -d "$apk_history/previous" && ! -e "$OUT" && ! -L "$OUT" ]]; then
        mv "$apk_history/previous" "$OUT"
      fi
    fi
    rmdir "$apk_history" 2>/dev/null || echo "Android build history: $apk_history" >&2
  fi
  rmdir "$shared_lock"
  exit "$rc"
}
cancel_android_build() {
  cancel_requested="$1"
  if [[ "$ninja_starting" == 1 ]]; then
    return
  fi
  trap '' INT TERM
  if [[ -n "$ninja_worker" ]]; then
    kill -TERM "$ninja_worker" 2>/dev/null || true
    wait "$ninja_worker" || true
  fi
  exit "$cancel_requested"
}
run_android_ninja() {
  local rc=0 jobs
  jobs="$(python3 -c '
import os
import sys

cores = os.cpu_count() or 1
if sys.argv[1] == "x86_64":
    cores //= 2
print(max(1, cores + int(os.environ.get("NINJA_CORE_ADDITION", "2"))))
' "$host_arch")"
  ninja_starting=1
  python3 -B "$ROOT_DIR/scripts/build_processes.py" "$ninja_bin" -j "$jobs" -C "$OUT" "$@" &
  ninja_worker=$!
  ninja_starting=0
  if [[ "$cancel_requested" != 0 ]]; then
    cancel_android_build "$cancel_requested"
  fi
  wait "$ninja_worker" || rc=$?
  ninja_worker=""
  return "$rc"
}
if ! mkdir "$shared_lock"; then
  echo "Another Chromium build holds $shared_lock." >&2
  exit 1
fi
trap cleanup_android_build EXIT
trap 'cancel_android_build 130' INT
trap 'cancel_android_build 143' TERM

# 旧实现会先覆盖 overlay，再直接复用旧 build.ninja，可能把 151 缓存
# 和 153 产品输入混在一起。构建只接受已完成迁移且可重放的干净源码。
verified_source="$(python3 "$ROOT_DIR/scripts/verify-build-source.py" --source "$SRC" --platform android)"
printf '%s\n' "$verified_source"
if [[ -z "$product_sha" ]]; then
  echo 'Android builds require a committed product checkout.' >&2
  exit 1
fi
committed_args="$(git -C "$REPO_ROOT" show "${product_sha}:apps/browser/args/aegis-android.gn")"
if [[ -z "$internal_profile" ]]; then
  default_args="$(aegis_android_gn_args <(printf '%s\n' "$committed_args") default "$host_arch")"
fi
verify_android_source_unchanged() {
  local current
  current="$(python3 "$ROOT_DIR/scripts/verify-build-source.py" --source "$SRC" --platform android)"
  if [[ "$current" != "$verified_source" ]]; then
    echo "Android source, Git dependencies or build tools changed during compilation." >&2
    return 1
  fi
}
gn_bin="$SRC/buildtools/linux64/gn"
ninja_bin="$SRC/third_party/ninja/ninja"
if [[ ! -x "$gn_bin" || ! -x "$ninja_bin" ]]; then
  echo 'Android builds require the pinned Chromium GN and Ninja binaries.' >&2
  exit 1
fi
ensure_depot_tools_on_path
if [[ -n "$bundle_profile" ]]; then
  if [[ ! "${GITHUB_RUN_ID:-}" =~ ^[1-9][0-9]{0,15}$ || "${GITHUB_RUN_ATTEMPT:-}" != 1 ||
        ! "${GITHUB_SHA:-}" =~ ^[0-9a-f]{40}$ ||
        "$OUT" != "$SRC/out/AegisAndroidDelivery-$GITHUB_RUN_ID-1" ||
        -L "$SRC/out" || -e "$OUT" || -L "$OUT" ]]; then
    echo "Android App Bundle requires a new output directory for this producer run." >&2
    exit 1
  fi
  cd "$SRC"
  mkdir -p out
  mkdir "$OUT"
  printf '%s\n%s\n' "$GITHUB_RUN_ID" "$GITHUB_SHA" > "$OUT/.aegis-producer"
  args="$default_args"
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
  args="$("$gn_bin" format --stdin <<< "$args")"
  "$gn_bin" gen "$OUT" --args="$args"
  aegis_android_verify_gn_args "$OUT" default "$gn_bin"
  verified_bundle_args="$(git hash-object --no-filters -- "$OUT/args.gn")"
  run_android_ninja chrome_public_bundle
  if [[ -L "$OUT/args.gn" || "$(git hash-object --no-filters -- "$OUT/args.gn")" != "$verified_bundle_args" ]]; then
    echo "Android App Bundle GN arguments changed during compilation." >&2
    exit 1
  fi
  verify_android_source_unchanged
  exit 0
fi
android_apk_inputs() {
  python3 -B - "$REPO_ROOT" "$SRC" "$OUT/args.gn" "$verified_source" "$product_sha" <<'PYINPUT'
import hashlib
import json
from pathlib import Path
import subprocess
import sys

product, chromium, gn_args = map(Path, sys.argv[1:4])
verified_source = json.loads(sys.argv[4])
product_sha = sys.argv[5]

if subprocess.check_output(['git', '-C', str(product), 'status', '--porcelain',
                            '--untracked-files=all', '--ignore-submodules=none'], text=True):
    sys.exit('Android APK builds require a clean product checkout.')

def head(checkout):
    return subprocess.check_output(['git', '-C', str(checkout), 'rev-parse', 'HEAD'],
                                   text=True).strip()

if head(product) != product_sha:
    sys.exit('Android APK product commit changed during compilation.')

print(json.dumps({
    'productSha': product_sha,
    'chromiumSha': head(chromium),
    'v8Sha': head(chromium / 'v8'),
    'gnArgsSha256': hashlib.sha256(gn_args.read_bytes()).hexdigest(),
    'androidDependenciesSha256': verified_source['dependenciesSha256'],
    'androidBuildToolsSha256': verified_source['buildToolsSha256'],
}, sort_keys=True))
PYINPUT
}

build_profile_apks() {
  local profile="$1" args="$2"
  local -a names=(ChromePublic.apk) targets=(chrome_public_apk)
  if [[ "$profile" != default ]]; then
    names+=(AegisAccessOptionsTest.apk)
    targets+=(aegis_access_options_test_apk)
  fi
  local name apk product_status
  product_status="$(git -C "$REPO_ROOT" status --porcelain --untracked-files=all --ignore-submodules=none)"
  if [[ -z "$product_sha" || "$product_sha" != "$(git -C "$REPO_ROOT" rev-parse HEAD)" || -n "$product_status" ]]; then
    echo "Android APK builds require a clean product checkout." >&2
    exit 1
  fi
  cd "$SRC"
  args="$("$gn_bin" format --stdin <<< "$args")"
  if [[ -e "$OUT" && ! -d "$OUT" ]]; then
    echo "Android APK output must be a directory: $OUT" >&2
    exit 1
  fi
  mkdir -p "$SRC/out"
  apk_history="$(mktemp -d "$SRC/out/.aegis-apk-history.${OUT##*/}.XXXXXX")"

  # Start with an empty graph. Prior outputs remain available for rollback and inspection.
  [[ ! -d "$OUT" ]] || mv "$OUT" "$apk_history/previous"
  apk_started=1
  mkdir "$OUT"
  "$gn_bin" gen "$OUT" --args="$args"
  aegis_android_verify_gn_args "$OUT" "$profile" "$gn_bin"

  local inputs
  inputs="$(android_apk_inputs)"
  echo "Building Android $profile APKs at $OUT…"
  run_android_ninja "${targets[@]}"
  for name in "${names[@]}"; do
    apk="$OUT/apks/$name"
    if [[ -L "$OUT/apks" || -L "$apk" || ! -f "$apk" ]]; then
      echo "Missing real APK from the Android $profile build: $apk" >&2
      exit 1
    fi
    if [[ -L "$apk.idsig" || ( -e "$apk.idsig" && ! -f "$apk.idsig" ) ]]; then
      echo "Invalid APK signature path: $apk.idsig" >&2
      exit 1
    fi
  done
  verify_android_source_unchanged
  if [[ "$(android_apk_inputs)" != "$inputs" ]]; then
    echo "Android APK build inputs changed during compilation." >&2
    exit 1
  fi
  if [[ "$profile" == default ]]; then
    python3 -B - "$OUT/apks/ChromePublic.apk" "$inputs" > "$OUT/.aegis-default-apk.json.tmp" <<'PYRECEIPT'
import hashlib
import json
import sys

apk, inputs = sys.argv[1:]
with open(apk, 'rb') as stream:
    apk_digest = hashlib.file_digest(stream, 'sha256').hexdigest()
receipt = json.loads(inputs)
receipt.update(schemaVersion=2, profile='default', apkSha256=apk_digest)
print(json.dumps(receipt, sort_keys=True))
PYRECEIPT
    if [[ -d "$OUT/.aegis-default-apk.json" ]]; then
      echo "Android default APK receipt path must be a file." >&2
      exit 1
    fi
    mv -f "$OUT/.aegis-default-apk.json.tmp" "$OUT/.aegis-default-apk.json"
  fi
  apk_committed=1
  for name in "${names[@]}"; do
    echo "APK: $OUT/apks/$name"
  done
}

if [[ -n "$internal_profile" ]]; then
  OUT="$SRC/out/$(aegis_android_internal_out_name "$internal_profile")"
  if [[ -n "${OUT_DIR:-}" || -L "$SRC/out" || -L "$OUT" ]]; then
    echo "内部 Access Options 构建只使用固定的实际输出目录：$OUT" >&2
    exit 1
  fi
  internal_args="$(aegis_android_gn_args <(printf '%s\n' "$committed_args") "internal-$internal_profile" "$host_arch")"
  build_profile_apks "internal-$internal_profile" "$internal_args"
  exit 0
fi
if [[ "$OUT" != "$SRC/out/AegisAndroid" || -L "$SRC/out" || -L "$OUT" ]]; then
  echo "Android 只使用固定的实际输出目录：$SRC/out/AegisAndroid" >&2
  exit 1
fi
build_profile_apks default "$default_args"
