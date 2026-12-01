#!/usr/bin/env bash
# 在 Linux 上编 chrome_public_apk。macOS 会立刻退出并说明原因。
set -euo pipefail
export GIT_NO_REPLACE_OBJECTS=1
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/common.sh"

SRC="$CHROMIUM_ROOT/src"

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
product_commit="$(git -C "$REPO_ROOT" rev-parse --verify HEAD)"
committed_args="$(git -C "$REPO_ROOT" show "${product_commit}:apps/browser/args/aegis-android.gn")"
committed_profile="$(git -C "$REPO_ROOT" show "${product_commit}:apps/browser/scripts/android-build-profile.sh")"
# shellcheck source=android-build-profile.sh
source <(printf '%s\n' "$committed_profile")
if [[ -z "$internal_profile" ]]; then
  default_args="$(aegis_android_gn_args <(printf '%s\n' "$committed_args") default "$host_arch")"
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

if [[ ! -d "$SRC" || -L "$SRC" ]]; then
  echo "Android builds require a real Chromium src directory: $SRC" >&2
  exit 1
fi
SRC="$(cd "$SRC" && pwd -P)"
CHROMIUM_ROOT="${SRC%/*}"
OUT="${OUT_DIR:-$SRC/out/AegisAndroid}"

if ! grep -q "android" "$CHROMIUM_ROOT/.gclient" 2>/dev/null; then
  echo ".gclient 没有 target_os android。先："
  echo "  bash $ROOT_DIR/scripts/enable-android-gclient.sh"
  echo "  pnpm --filter @gcsa-aegis/browser sync"
  exit 1
fi

verify_bundle_source_drivers() {
  local driver
  for driver in scripts/verify-build-source.py scripts/ci/candidate.py scripts/release-contract.py; do
    if [[ -L "$ROOT_DIR/$driver" ]] ||
        ! git -C "$REPO_ROOT" show "${product_commit}:apps/browser/$driver" | cmp -s - "$ROOT_DIR/$driver"; then
      echo "Android App Bundle source driver differs from the producer commit: $driver" >&2
      return 1
    fi
  done
}

build_app_bundle() {
  local args verified_source
  if [[ "${GITHUB_SHA:-}" != "$product_commit" ]]; then
    echo "Android App Bundle product commit differs from the producer run." >&2
    exit 1
  fi
  if [[ ! "${GITHUB_RUN_ID:-}" =~ ^[1-9][0-9]{0,15}$ || "${GITHUB_RUN_ATTEMPT:-}" != 1 ||
        "$OUT" != "$SRC/out/AegisAndroidDelivery-$GITHUB_RUN_ID-1" ||
        -L "$SRC/out" || -e "$OUT" || -L "$OUT" ]]; then
    echo "Android App Bundle requires a new output directory for this producer run." >&2
    exit 1
  fi
  trap_build_cancellation
  acquire_source_lock
  verify_bundle_source_drivers
  verified_source="$(python3 "$ROOT_DIR/scripts/verify-build-source.py" --source "$SRC" --platform android \
    --product-commit "$product_commit")"
  printf '%s\n' "$verified_source"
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
  build_android_targets chrome_public_bundle
  verify_bundle_source_drivers
  if ! python3 "$ROOT_DIR/scripts/verify-build-source.py" --source "$SRC" --platform android \
      --product-commit "$product_commit" --source-baseline "$verified_source" >/dev/null ||
      [[ "$(git -C "$REPO_ROOT" rev-parse HEAD)" != "$product_commit" ]]; then
    echo "Android App Bundle source changed during compilation." >&2
    exit 1
  fi
  if ! aegis_android_gn_args_match <(printf '%s\n' "$args") "$OUT/args.gn"; then
    echo "Android App Bundle GN arguments changed during compilation." >&2
    exit 1
  fi
  aegis_android_verify_gn_args "$OUT" default
  # Consume the checkout's bundletool under the same lock as the build. The
  # producer signs and inspects only these run-specific files afterwards.
  mkdir "$OUT/validation"
  cp "$SRC/third_party/android_build_tools/bundletool/cipd/bundletool.jar" "$OUT/validation/bundletool.jar"
  cp "$OUT/apks/ChromePublic.aab" "$OUT/validation/ChromePublic.aab"
}

worker=""
starting=0
cancel_status=0
owns_build_lock=0
owns_source_lock=0

release_android_build_locks() {
  local rc=$?
  trap - EXIT
  trap '' HUP INT TERM
  if [[ -n "$worker" ]]; then
    kill -TERM "$worker" 2>/dev/null || true
    wait "$worker" || true
  fi
  if [[ "$owns_build_lock" == 1 ]]; then rmdir "$build_lock"; fi
  if [[ "$owns_source_lock" == 1 ]]; then rmdir "$source_lock"; fi
  exit "$rc"
}

cancel_android_build() {
  if [[ "$cancel_status" == 0 ]]; then cancel_status="$1"; fi
  if [[ "$starting" == 0 ]]; then exit "$cancel_status"; fi
}

trap_build_cancellation() {
  source_lock="$(cd -P "$SRC" && cd .. && pwd -P)/.aegis-ci-lock"
  starting=1
  trap release_android_build_locks EXIT
  trap 'cancel_android_build 129' HUP
  trap 'cancel_android_build 130' INT
  trap 'cancel_android_build 143' TERM
}

acquire_source_lock() {
  if [[ "$cancel_status" != 0 ]]; then exit "$cancel_status"; fi
  if (trap '' HUP INT TERM; mkdir "$source_lock"); then
    owns_source_lock=1
  else
    if [[ "$cancel_status" != 0 ]]; then exit "$cancel_status"; fi
    echo "Another Chromium build holds $source_lock." >&2
    exit 1
  fi
  starting=0
  if [[ "$cancel_status" != 0 ]]; then exit "$cancel_status"; fi
}

open_apk_output() {
  identity_dir="$OUT/.aegis"
  build_lock="$identity_dir/build.lock"
  local path
  for path in "$identity_dir" "$OUT/apks" "$OUT/args.gn" "$OUT/build.ninja" "$@"; do
    if [[ -L "$path" ]]; then
      echo "Android APK build paths must not use symlinks: $path" >&2
      exit 1
    fi
  done
  mkdir -p "$identity_dir"
  trap_build_cancellation
  if (trap '' HUP INT TERM; mkdir "$build_lock"); then
    owns_build_lock=1
  else
    if [[ "$cancel_status" != 0 ]]; then exit "$cancel_status"; fi
    echo "Another Android build or package operation holds $build_lock." >&2
    exit 1
  fi
  acquire_source_lock
}

archive_apk_outputs() {
  local history="" prior
  for prior in "$@"; do
    if [[ -e "$prior" || -L "$prior" ]]; then
      if [[ -z "$history" ]]; then history="$(mktemp -d "$identity_dir/history.XXXXXX")"; fi
      mv "$prior" "$history/"
    fi
  done
}

archive_apk_build_tree() (
  shopt -s dotglob nullglob
  local path
  local -a outputs=()
  for path in "$OUT"/*; do
    if [[ "$path" != "$identity_dir" && "$path" != "$OUT/.aegis-ci" ]]; then
      outputs+=("$path")
    fi
  done
  if (( ${#outputs[@]} > 0 )); then
    local -a retained=("$identity_dir"/previous-build.*)
    if (( ${#retained[@]} > 0 )); then
      echo "Move the retained Android APK build archive before rebuilding: ${retained[0]}" >&2
      exit 1
    fi
    local archive
    archive="$(mktemp -d "$identity_dir/previous-build.XXXXXX")"
    mv "${outputs[@]}" "$archive/"
  fi
  mkdir -p "$OUT/apks"
)

build_android_targets() {
  local build_status=0
  local committed_worker jobs
  committed_worker="$(git -C "$REPO_ROOT" show "${product_commit}:apps/browser/scripts/build_processes.py")"
  jobs="$(python3 -B -c 'import os
available = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else (os.cpu_count() or 1)
jobs = max(1, available + int(os.environ.get("NINJA_CORE_ADDITION", "2")))
limit = os.environ.get("NINJA_CORE_LIMIT")
if limit:
    limit = int(limit)
    if limit < 1:
        raise SystemExit("NINJA_CORE_LIMIT must be a positive integer")
    jobs = min(jobs, limit)
print(jobs)')"
  starting=1
  python3 -B -c "$committed_worker" "$ninja_bin" -C "$OUT" -j "$jobs" "$@" &
  worker=$!
  starting=0
  if [[ "$cancel_status" != 0 ]]; then exit "$cancel_status"; fi
  wait "$worker" || build_status=$?
  worker=""
  return "$build_status"
}

verify_apk_producer() {
  local product_status
  if [[ "$(git -C "$REPO_ROOT" rev-parse HEAD)" != "$product_commit" ]]; then
    echo "Product checkout differs from the Android producer commit." >&2
    return 1
  fi
  product_status="$(git -C "$REPO_ROOT" status --porcelain)"
  if [[ -n "$product_status" ]]; then
    echo "$1 require a clean product checkout." >&2
    return 1
  fi
  node "$ROOT_DIR/scripts/write-build-identity.mjs" --verify-android-drivers "$product_commit"
}

ninja_bin="$SRC/third_party/ninja/ninja"
if [[ ! -x "$ninja_bin" ]]; then
  echo "Missing checkout Ninja executable: $ninja_bin" >&2
  exit 1
fi
if [[ -n "$bundle_profile" ]]; then
  build_app_bundle
  exit 0
fi

gn_bin="$SRC/buildtools/linux64/gn"
if [[ ! -x "$gn_bin" ]]; then
  echo "Missing checkout GN executable: $gn_bin" >&2
  exit 1
fi

if [[ -n "$internal_profile" ]]; then
  # 内部 DEV / Alpha 构建使用独立输出目录，不进入 package:android 产物路径。
  OUT="$SRC/out/$(aegis_android_internal_out_name "$internal_profile")"
  if [[ -n "${OUT_DIR:-}" || -L "$SRC/out" || -L "$OUT" ]]; then
    echo "内部 Access Options 构建只使用固定的实际输出目录：$OUT" >&2
    exit 1
  fi
  identity_script="$ROOT_DIR/scripts/write-build-identity.mjs"
  internal_args="$(aegis_android_gn_args <(printf '%s\n' "$committed_args") "internal-$internal_profile" "$host_arch")"
  ensure_depot_tools_on_path
  cd "$SRC"
  internal_args="$("$gn_bin" format --stdin <<< "$internal_args")"
  internal_apks=("$OUT/apks/ChromePublic.apk" "$OUT/apks/AegisAccessOptionsTest.apk")
  open_apk_output "${internal_apks[@]}"
  verify_apk_producer "Internal Android APKs"
  verified_source="$(python3 "$ROOT_DIR/scripts/verify-build-source.py" --source "$SRC" --platform android \
    --product-commit "$product_commit")"
  printf '%s\n' "$verified_source"
  export CHROMIUM_SRC="$SRC" AEGIS_IDENTITY_TARGET=android
  build_input="$identity_dir/build-input.json"
  build_manifest="$identity_dir/build-manifest.json"
  archive_apk_build_tree
  archive_apk_outputs "$build_manifest" "$build_manifest.sha256" "$build_input" "$build_input.sha256"
  echo "Generating $OUT with internal $internal_profile Access Options…"
  "$gn_bin" gen "$OUT" --args="$internal_args"
  aegis_android_verify_gn_args "$OUT" "internal-$internal_profile" "$gn_bin"
  artifact_flags=(--artifact "${internal_apks[0]}" --artifact "${internal_apks[1]}")
  node "$identity_script" --phase begin --out-dir "$OUT" --lock "$build_lock" "${artifact_flags[@]}" \
    --output "$build_input" --product-commit "$product_commit" --android-source-baseline "$verified_source"
  build_android_targets chrome_public_apk aegis_access_options_test_apk
  if ! python3 "$ROOT_DIR/scripts/verify-build-source.py" --source "$SRC" --platform android \
    --product-commit "$product_commit" --source-baseline "$verified_source" >/dev/null; then
    echo "Internal Android APK source changed during compilation." >&2
    exit 1
  fi
  product_status="$(git -C "$REPO_ROOT" status --porcelain)"
  if [[ "$(git -C "$REPO_ROOT" rev-parse HEAD)" != "$product_commit" || -n "$product_status" ]]; then
    echo "Internal Android APK source changed during compilation." >&2
    exit 1
  fi
  if ! aegis_android_gn_args_match <(printf '%s\n' "$internal_args") "$OUT/args.gn"; then
    echo "Internal Android APK GN arguments changed during compilation." >&2
    exit 1
  fi
  aegis_android_verify_gn_args "$OUT" "internal-$internal_profile" "$gn_bin"
  node "$identity_script" --verify-android-drivers "$product_commit"
  for apk in "${internal_apks[@]}"; do
    if [[ -L "$OUT/apks" || -L "$apk" || ! -f "$apk" ]]; then
      echo "Internal Android build did not produce $apk." >&2
      exit 1
    fi
  done
  node "$identity_script" --phase finalize --out-dir "$OUT" --lock "$build_lock" "${artifact_flags[@]}" \
    --input "$build_input" --output "$build_manifest" --product-commit "$product_commit"
  echo "Internal APK: $OUT/apks/ChromePublic.apk"
  echo "Instrumentation APK: $OUT/apks/AegisAccessOptionsTest.apk"
  exit 0
fi
if [[ "$OUT" != "$SRC/out/AegisAndroid" || -L "$SRC/out" || -L "$OUT" ]]; then
  echo "Android 只使用固定的实际输出目录：$SRC/out/AegisAndroid" >&2
  exit 1
fi
ensure_depot_tools_on_path
cd "$SRC"
# GN formats args.gn as it writes it. Generate a fresh graph for the committed profile.
default_args="$("$gn_bin" format --stdin <<< "$default_args")"
open_apk_output "$OUT/apks/ChromePublic.apk"
verify_apk_producer "Default Android APKs"
verified_source="$(python3 "$ROOT_DIR/scripts/verify-build-source.py" --source "$SRC" --platform android \
  --product-commit "$product_commit")"
printf '%s\n' "$verified_source"
apk="$OUT/apks/ChromePublic.apk"
build_input="$identity_dir/build-input.json"
build_manifest="$identity_dir/build-manifest.json"
identity_script="$ROOT_DIR/scripts/write-build-identity.mjs"
export CHROMIUM_SRC="$SRC" AEGIS_IDENTITY_TARGET=android
archive_apk_build_tree
archive_apk_outputs "$build_manifest" "$build_manifest.sha256" "$build_input" "$build_input.sha256"

echo "Generating $OUT with aegis-android.gn…"
"$gn_bin" gen "$OUT" --args="$default_args"
aegis_android_verify_gn_args "$OUT" default "$gn_bin"
node "$identity_script" --phase begin --out-dir "$OUT" --lock "$build_lock" \
  --artifact "$apk" --output "$build_input" --product-commit "$product_commit" \
  --android-source-baseline "$verified_source"

echo "Building chrome_public_apk at $OUT…"
build_android_targets chrome_public_apk
node "$identity_script" --phase finalize --out-dir "$OUT" --lock "$build_lock" \
  --artifact "$apk" --input "$build_input" --output "$build_manifest" --product-commit "$product_commit"
echo "APK: $OUT/apks/ChromePublic.apk"
ls -lh "$OUT/apks/ChromePublic.apk"
