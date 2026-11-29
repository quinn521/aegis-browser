#!/usr/bin/env bash
# 在 Linux 上编 chrome_public_apk。macOS 会立刻退出并说明原因。
set -euo pipefail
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
  default_args="$(aegis_android_gn_args "$ARGS_FILE" default "$host_arch")"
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
if ! mkdir "$shared_lock"; then
  echo "Another Chromium build holds $shared_lock." >&2
  exit 1
fi
trap 'rmdir "$shared_lock"' EXIT

# 旧实现会先覆盖 overlay，再直接复用旧 build.ninja，可能把 151 缓存
# 和 153 产品输入混在一起。构建只接受已完成迁移且可重放的干净源码。
verified_source="$(python3 "$ROOT_DIR/scripts/verify-build-source.py" --source "$SRC" --platform android)"
printf '%s\n' "$verified_source"
verify_android_source_unchanged() {
  local current
  current="$(python3 "$ROOT_DIR/scripts/verify-build-source.py" --source "$SRC" --platform android)"
  if [[ "$current" != "$verified_source" ]]; then
    echo "Android source, Git dependencies or build tools changed during compilation." >&2
    return 1
  fi
}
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
  args="$(gn format --stdin <<< "$args")"
  gn gen "$OUT" --args="$args"
  aegis_android_verify_gn_args "$OUT" default
  verified_bundle_args="$(git hash-object --no-filters -- "$OUT/args.gn")"
  autoninja -C "$OUT" chrome_public_bundle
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

android_record_output_cache() {
  python3 -B - "$ROOT_DIR/scripts" "$OUT" "$1" "$2" <<'PYCACHE'
from pathlib import Path
import sys

sys.path.insert(0, sys.argv[1])
from ci.candidate import android_output_cache

android_output_cache(Path(sys.argv[2]), sys.argv[3], complete=sys.argv[4] == 'complete')
PYCACHE
}

build_profile_apks() (
  local profile="$1" args="$2"
  local -a names=(ChromePublic.apk) targets=(chrome_public_apk)
  if [[ "$profile" != default ]]; then
    names+=(AegisAccessOptionsTest.apk)
    targets+=(aegis_access_options_test_apk)
  fi
  local -a artifacts=()
  local name apk product_status
  product_status="$(git -C "$REPO_ROOT" status --porcelain --untracked-files=all --ignore-submodules=none)"
  if [[ -z "$product_sha" || "$product_sha" != "$(git -C "$REPO_ROOT" rev-parse HEAD)" || -n "$product_status" ]]; then
    echo "Android APK builds require a clean product checkout." >&2
    exit 1
  fi
  for name in "${names[@]}"; do
    artifacts+=("$name" "$name.idsig")
  done

  ensure_depot_tools_on_path
  cd "$SRC"
  mkdir -p "$OUT"
  args="$(gn format --stdin <<< "$args")"
  local cache_key
  cache_key="$(printf '%s\0' "$product_sha" "$verified_source" "$profile" "$host_arch" "$args" |
    git hash-object --stdin)"
  android_record_output_cache "$cache_key" begin
  local backup="$OUT/.aegis-apk-build.lock"
  if ! mkdir "$backup"; then
    echo "Another APK build holds $backup." >&2
    exit 1
  fi
  local prepared=0 committed=0
  cleanup_apk_build() {
    local rc=$? index name apk
    trap - EXIT
    set +e
    for ((index = 0; index < prepared; index++)); do
      name="${artifacts[$index]}"
      apk="$OUT/apks/$name"
      if [[ "$committed" == 1 ]]; then
        [[ ! -f "$backup/$name" ]] || unlink "$backup/$name"
      elif [[ ! -L "$OUT/apks" && ( ! -d "$apk" || -L "$apk" ) ]]; then
        [[ ! -e "$apk" && ! -L "$apk" ]] || unlink "$apk"
        if [[ -f "$backup/$name" ]]; then
          mv "$backup/$name" "$apk"
        fi
      fi
    done
    if [[ "$committed" == 0 && -f "$OUT/.aegis-android-cache-inputs" ]]; then
      unlink "$OUT/.aegis-android-cache-inputs"
    fi
    [[ ! -f "$backup/receipt" ]] || unlink "$backup/receipt"
    rmdir "$backup" || echo "APK recovery files remain at $backup." >&2
    exit "$rc"
  }
  trap cleanup_apk_build EXIT

  if [[ -f "$OUT/build.ninja" ]] &&
      ! aegis_android_gn_args_match <(printf '%s\n' "$args") "$OUT/args.gn"; then
    if [[ "$profile" != default ]]; then
      echo "已有内部 Android 构建参数与当前配置不同；请先核对并重新生成，禁止沿用旧构建图。" >&2
    else
      echo "已有 Android 构建参数与当前配置不同；请先核对并重新生成，禁止沿用旧构建图。" >&2
    fi
    exit 1
  fi
  gn gen "$OUT" --args="$args"
  aegis_android_verify_gn_args "$OUT" "$profile"

  local inputs
  inputs="$(android_apk_inputs)"
  # A restored APK may be newer than its graph. Build every required APK again.
  for name in "${artifacts[@]}"; do
    apk="$OUT/apks/$name"
    if [[ -L "$OUT/apks" || -L "$apk" || ( -e "$apk" && ! -f "$apk" ) ]]; then
      echo "Android APK output must use real paths inside $OUT." >&2
      exit 1
    fi
    if [[ -f "$apk" ]]; then
      mv "$apk" "$backup/$name"
    fi
    prepared=$((prepared + 1))
  done

  echo "Building Android $profile APKs at $OUT…"
  autoninja -C "$OUT" "${targets[@]}"
  for name in "${artifacts[@]}"; do
    apk="$OUT/apks/$name"
    if [[ -L "$OUT/apks" || -L "$apk" || ( -e "$apk" && ! -f "$apk" ) ]]; then
      echo "Android APK output must use real paths inside $OUT." >&2
      exit 1
    fi
  done
  for name in "${names[@]}"; do
    apk="$OUT/apks/$name"
    if [[ ! -f "$apk" ]]; then
      echo "Missing real APK from the Android $profile build: $apk" >&2
      exit 1
    fi
  done
  verify_android_source_unchanged
  if [[ "$(android_apk_inputs)" != "$inputs" ]]; then
    echo "Android APK build inputs changed during compilation." >&2
    exit 1
  fi
  android_record_output_cache "$cache_key" complete
  if [[ "$profile" == default ]]; then
    python3 -B - "$OUT/apks/ChromePublic.apk" "$inputs" > "$backup/receipt" <<'PYRECEIPT'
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
    mv -f "$backup/receipt" "$OUT/.aegis-default-apk.json"
  fi
  committed=1
  for name in "${names[@]}"; do
    echo "APK: $OUT/apks/$name"
  done
)

if [[ -n "$internal_profile" ]]; then
  OUT="$SRC/out/$(aegis_android_internal_out_name "$internal_profile")"
  if [[ -n "${OUT_DIR:-}" || -L "$SRC/out" || -L "$OUT" ]]; then
    echo "内部 Access Options 构建只使用固定的实际输出目录：$OUT" >&2
    exit 1
  fi
  internal_args="$(aegis_android_gn_args "$ARGS_FILE" "internal-$internal_profile" "$host_arch")"
  build_profile_apks "internal-$internal_profile" "$internal_args"
  exit 0
fi
if [[ "$OUT" != "$SRC/out/AegisAndroid" || -L "$SRC/out" || -L "$OUT" ]]; then
  echo "Android 只使用固定的实际输出目录：$SRC/out/AegisAndroid" >&2
  exit 1
fi
build_profile_apks default "$default_args"
