#!/usr/bin/env bash
# 在 Linux 上编 chrome_public_apk。macOS 会立刻退出并说明原因。
set -euo pipefail
export GIT_NO_REPLACE_OBJECTS=1
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/common.sh"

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
product_top="$(git -C "$ROOT_DIR" rev-parse --show-toplevel 2>/dev/null || true)"
product_commit=""
committed_args=""
default_args=""
has_profile_helper=0
if [[ -n "$product_top" ]]; then
  rel_prefix="$(git -C "$ROOT_DIR" rev-parse --show-prefix 2>/dev/null || true)"
  product_commit="$(git -C "$product_top" rev-parse --verify HEAD 2>/dev/null || true)"
fi
if [[ -n "$product_commit" ]] &&
   git -C "$product_top" cat-file -e "${product_commit}:${rel_prefix}args/aegis-android.gn" 2>/dev/null &&
   git -C "$product_top" cat-file -e "${product_commit}:${rel_prefix}scripts/android-build-profile.sh" 2>/dev/null; then
  committed_args="$(git -C "$product_top" show "${product_commit}:${rel_prefix}args/aegis-android.gn")"
  committed_profile="$(git -C "$product_top" show "${product_commit}:${rel_prefix}scripts/android-build-profile.sh")"
  has_profile_helper=1
  # shellcheck source=android-build-profile.sh
  source <(printf '%s\n' "$committed_profile")
  if [[ -z "$internal_profile" ]]; then
    default_args="$(aegis_android_gn_args <(printf '%s\n' "$committed_args") default "$host_arch")"
  fi
elif [[ -f "$ARGS_FILE" && -f "$ROOT_DIR/scripts/android-build-profile.sh" ]]; then
  product_top=""
  product_commit=""
  committed_args="$(cat "$ARGS_FILE")"
  has_profile_helper=1
  # shellcheck source=android-build-profile.sh
  source "$ROOT_DIR/scripts/android-build-profile.sh"
  if [[ -z "$internal_profile" ]]; then
    default_args="$(aegis_android_gn_args "$ARGS_FILE" default "$host_arch")"
  fi
else
  committed_args=""
  default_args=""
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

# Bind all later tool arguments to the same physical site as the lock.
requested_root="$CHROMIUM_ROOT"
if [[ ! -d "$requested_root" ]]; then
  echo "Chromium root missing: $requested_root" >&2
  exit 1
fi
CHROMIUM_ROOT="$(cd -P -- "$requested_root" && pwd -P)"
SRC="$CHROMIUM_ROOT/src"
if [[ -n "$internal_profile" ]]; then
  internal_out_name="$(aegis_android_internal_out_name "$internal_profile")"
  OUT="${OUT_DIR:-$SRC/out/$internal_out_name}"
  if [[ "$OUT" == "$requested_root/src/out/"* ]]; then
    OUT="$SRC/out/${OUT#"$requested_root/src/out/"}"
  fi
  if [[ "$(dirname "$OUT")" != "$SRC/out" ]] ||
     ! [[ "$(basename "$OUT")" =~ ^${internal_out_name}(-[A-Za-z0-9][A-Za-z0-9._-]{0,31})?$ ]] ||
     [[ "$(basename "$OUT")" == *..* ]]; then
    echo "内部 Access Options 构建只使用受保护的内部输出目录：$SRC/out/$internal_out_name（或 $internal_out_name-<后缀>）" >&2
    exit 1
  fi
else
  OUT="${OUT_DIR:-$SRC/out/AegisAndroid}"
  if [[ "$OUT" == "$requested_root/src/out/"* ]]; then
    OUT="$SRC/out/${OUT#"$requested_root/src/out/"}"
  fi
fi
# APK receipts and delivery handoffs require outputs without group or other write access.
umask "$(printf '%04o' "$(( $(umask) | 0022 ))")"
if [[ -z "$bundle_profile" ]]; then
  python3 -ISB - "$SRC" "$OUT" "$internal_profile" <<'PY'
from pathlib import Path
import re
import sys
source, output = map(Path, sys.argv[1:3])
internal = sys.argv[3]
lower = output.name.lower()
reserved_internal = (
    lower in ('aegisandroidinternalalpha', 'aegisandroidinternaldebug')
    or lower.startswith(('aegisandroidinternalalpha-', 'aegisandroidinternaldebug-'))
)
if (output.parent != source / 'out' or output.resolve() != output
        or not re.fullmatch('[A-Za-z0-9][A-Za-z0-9._-]{0,63}', output.name)
        or '..' in output.name or output.name.startswith('AegisAndroidDelivery-')
        or lower == 'aegisandroidcandidate'
        or (not internal and reserved_internal)):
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
  if [[ -n "$bundle_profile" ]]; then
    private_profile=aab
  elif [[ -n "$internal_profile" ]]; then
    private_profile=internal
  fi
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
if [[ -z "$default_args" && -z "$internal_profile" ]]; then
  committed_args="$(cat "$ARGS_FILE")"
  default_args="$committed_args"
  if [[ "$host_arch" == aarch64 || "$host_arch" == arm64 ]]; then
    default_args+=$'\nhost_cpu = "x64"'
  fi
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

android_access_core() {
  if [[ -n "$product_commit" ]]; then
    bash -c "$core_script" build-android-access-core.sh "$SRC" "$OUT" --product "$product_top" "$product_commit" "$@" </dev/null
  else
    bash "$ROOT_DIR/scripts/build-android-access-core.sh" "$SRC" "$OUT" "$@"
  fi
}

cleanup_access_core() {
  trap - EXIT
  if [[ -L "$SRC/out/.aegis-access-input" || -e "$SRC/out/.aegis-access-input" ]]; then
    android_access_core --cleanup
  fi
}

stage_access_core() {
  if [[ -n "$product_commit" ]]; then
    core_script="$(git --no-replace-objects -C "$product_top" show "${product_commit}:${rel_prefix}scripts/build-android-access-core.sh")"
  fi
  android_access_core
  trap cleanup_access_core EXIT
}

verify_bundle_source_drivers() {
  if [[ -z "$product_top" ]]; then return 0; fi
  local driver
  for driver in scripts/build-android-access-core.sh scripts/verify-build-source.py scripts/ci/candidate.py scripts/release-contract.py \
      scripts/macos_sparkle.py scripts/android_version.py \
      scripts/ci/android_build_snapshot.py scripts/ci/android_cipd.py; do
    if [[ -L "$ROOT_DIR/$driver" ]] ||
        ! git -C "$product_top" show "${product_commit}:${rel_prefix}$driver" | cmp -s - "$ROOT_DIR/$driver"; then
      echo "Android App Bundle source driver differs from the producer commit: $driver" >&2
      return 1
    fi
  done
}

# 旧实现会先覆盖 overlay，再直接复用旧 build.ninja，可能把 151 缓存
# 和 153 产品输入混在一起。构建只接受已完成迁移且可重放的干净源码。
if [[ -n "$bundle_profile" || -n "${AEGIS_ANDROID_PRIVATE_JOB:-}" ]]; then
  if [[ -n "$bundle_profile" ]]; then verify_bundle_source_drivers; fi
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
  args="$default_args"
  if [[ ! "${AEGIS_ANDROID_VERSION_NAME:-}" =~ ^(0|[1-9][0-9]*)(\.(0|[1-9][0-9]*)){2,3}$ ||
        ! "${AEGIS_ANDROID_VERSION_CODE:-}" =~ ^[1-9][0-9]*$ ]]; then
    echo "Android App Bundle requires committed versionName and versionCode." >&2
    exit 1
  fi
  case "$bundle_profile" in
    alpha) browser_channel=canary; product_channel=alpha ;;
    beta) browser_channel=beta; product_channel=beta ;;
    release) browser_channel=stable; product_channel=stable ;;
  esac
  args="$(sed -E "s/^android_override_version_name = .*/android_override_version_name = \"$AEGIS_ANDROID_VERSION_NAME\"/;
    s/^android_channel = .*/android_channel = \"$browser_channel\"/;
    s/^aegis_android_access_product_channel = .*/aegis_android_access_product_channel = \"$product_channel\"/;
    s/^android_override_version_code = .*/android_override_version_code = \"$AEGIS_ANDROID_VERSION_CODE\"/" <<< "$args")"
  if [[ "$bundle_profile" == release ]]; then
    args="$(sed -E 's/^symbol_level = [0-9]+$/symbol_level = 1/' <<< "$args")"
    if ! grep -qx 'symbol_level = 1' <<< "$args"; then
      echo "Android Release requires effective native symbol generation." >&2
      exit 1
    fi
  fi
  args="$(printf '%s\n%s' "$args" 'debuggable_apks = false')"
  if [[ "$bundle_profile" != release ]]; then
    stage_access_core
  fi
  bash "$ROOT_DIR/scripts/build-android-torrent.sh" "$OUT"
  configure_delivery_ccache
  "$GN" gen "$OUT" --args="$args" --fail-on-unused-args
  if (( has_profile_helper )); then aegis_android_verify_gn_args "$OUT" "bundle-$bundle_profile" "$GN"; fi
  autoninja -C "$OUT" chrome_public_bundle
  if [[ "$bundle_profile" != release ]]; then cleanup_access_core; fi
  python3 -B "$ROOT_DIR/scripts/verify-file-viewer-resources.py" --product --src "$SRC" --out "$OUT" "$OUT/apks/ChromePublic.aab"
  if [[ -z "${AEGIS_ANDROID_PRIVATE_JOB:-}" ]]; then
    verify_bundle_source_drivers
    if ! python3 "$ROOT_DIR/scripts/verify-build-source.py" --source "$SRC" --platform android >/dev/null ||
        ( [[ -n "$product_top" ]] && [[ "$(git -C "$product_top" rev-parse HEAD)" != "$product_commit" ]] ); then
      echo "Android App Bundle source changed during compilation." >&2
      exit 1
    fi
  fi
  if (( has_profile_helper )); then
    if ! aegis_android_gn_args_match <(printf '%s\n' "$args") "$OUT/args.gn"; then
      echo "Android App Bundle GN arguments changed during compilation." >&2
      exit 1
    fi
    aegis_android_verify_gn_args "$OUT" "bundle-$bundle_profile" "$GN"
  fi
  exit 0
fi
ensure_depot_tools_on_path

selected_profile=default
apk_targets=(chrome_public_apk)
if [[ -n "$internal_profile" ]]; then
  selected_profile="internal-$internal_profile"
  profile_args="$(aegis_android_gn_args <(printf '%s\n' "$committed_args") "$selected_profile" "$host_arch")"
  apk_targets=(chrome_public_apk aegis_access_options_test_apk)
else
  profile_args="$default_args"
fi

apk_args_match() {
  if (( has_profile_helper )); then
    aegis_android_gn_args_match "$1" "$2"
  else
    gn_args_match "$1" "$2"
  fi
}

cd "$SRC"
bash "$ROOT_DIR/scripts/build-android-torrent.sh" "$OUT"
if [[ -z "${AEGIS_ANDROID_PRIVATE_JOB:-}" ]]; then
  # Replace any retained candidate graph from the old shared output before Ninja.
  android_apk_receipt begin "$SRC" "$OUT" --product-commit "$product_commit" --verified-source "$verified_source"
  echo "Generating $OUT with $selected_profile…"
  "$GN" gen "$OUT" --args="$profile_args" --fail-on-unused-args
elif [[ -f "$OUT/build.ninja" ]]; then
  if ! apk_args_match <(printf '%s\n' "$profile_args") "$OUT/args.gn"; then
    echo "已有 Android 构建参数与当前配置不同；请先核对并重新生成，禁止沿用旧构建图。" >&2
    exit 1
  fi
else
  echo "Generating $OUT with $selected_profile…"
  "$GN" gen "$OUT" --args="$profile_args" --fail-on-unused-args
fi
if (( has_profile_helper )); then aegis_android_verify_gn_args "$OUT" "$selected_profile" "$GN"; fi

stage_access_core
echo "Building ${apk_targets[*]} at $OUT…"
autoninja -C "$OUT" "${apk_targets[@]}"
cleanup_access_core
if [[ -z "${AEGIS_ANDROID_PRIVATE_JOB:-}" ]] || (( has_profile_helper )); then
  apk_args_match <(printf '%s\n' "$profile_args") "$OUT/args.gn" || {
    echo 'Android APK build args changed or differ from the product template.' >&2
    exit 1
  }
fi
if (( has_profile_helper )); then aegis_android_verify_gn_args "$OUT" "$selected_profile" "$GN"; fi
if [[ -n "$internal_profile" ]]; then
  for apk in "$OUT/apks/ChromePublic.apk" "$OUT/apks/AegisAccessOptionsTest.apk"; do
    if [[ -L "$OUT/apks" || -L "$apk" || ! -f "$apk" ]]; then
      echo "Internal Android build did not produce $apk." >&2
      exit 1
    fi
  done
fi
python3 -B "$ROOT_DIR/scripts/verify-file-viewer-resources.py" --product --src "$SRC" --out "$OUT" "$OUT/apks/ChromePublic.apk"
if [[ -z "${AEGIS_ANDROID_PRIVATE_JOB:-}" ]]; then
  android_apk_receipt seal "$SRC" "$OUT"
fi
echo "APK: $OUT/apks/ChromePublic.apk"
if [[ -n "$internal_profile" ]]; then
  echo "Instrumentation APK: $OUT/apks/AegisAccessOptionsTest.apk"
fi
ls -lh "$OUT/apks/ChromePublic.apk"
