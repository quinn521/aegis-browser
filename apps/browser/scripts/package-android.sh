#!/usr/bin/env bash
# 把 ChromePublic.apk 拷成可侧载的 GCSA-aegis.apk（包名 com.gcsa.aegis）。
set -euo pipefail
requested_site="${CHROMIUM_ROOT:-}"
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/common.sh"

legacy_apk_args=()
if [[ "$#" == 1 && "$1" == --legacy-unbound-apk ]]; then
  legacy_apk_args=(--legacy-unbound-apk)
elif [[ "$#" != 0 ]]; then
  echo 'Usage: package-android.sh [--legacy-unbound-apk]' >&2
  exit 2
fi
umask "$(printf '%04o' "$(( $(umask) | 0022 ))")"

SRC="${CHROMIUM_SRC:-$CHROMIUM_ROOT/src}"
requested_src="$SRC"
versions="$(python3 -ISB "$ROOT_DIR/scripts/verify-build-source.py" --android-package-inputs versions)"
read -r VERSION APP_VERSION <<< "$versions"
DIST_ROOT="${DIST_DIR:-$ROOT_DIR/dist}"

safe_path_component() {
  local value="$1"
  [[ "$value" =~ ^[0-9A-Za-z][0-9A-Za-z._-]{0,63}$ ]] && \
    [[ "$value" != *..* ]]
}
if ! safe_path_component "$VERSION" || ! safe_path_component "$APP_VERSION" || \
   ! safe_path_component "${AEGIS_PACKAGE_VERSION:-$APP_VERSION}"; then
  echo "Unsafe Android package version path component." >&2
  exit 1
fi
if [[ "${AEGIS_PACKAGE_VERSION:-$APP_VERSION}" != "$APP_VERSION" ]]; then
  echo "指定的打包版本与 Android 实际产品版本不一致。" >&2
  exit 1
fi
if [[ ! -d "$SRC" || -L "$SRC" ]]; then
  echo "Chromium source must be a real directory: $SRC" >&2
  exit 1
fi
SRC="$(cd "$SRC" && pwd -P)"
caller_source="$SRC"
expected_identity="$(android_apk_receipt site-identity "$SRC")"
source_site="${SRC%/*}"
# Prefer the registered checkout view, including any nested output mounts.
registered=""
packaging_site=""
if [[ -d "$CHROMIUM_ROOT" ]]; then
  CHROMIUM_ROOT="$(cd -P -- "$CHROMIUM_ROOT" && pwd -P)"
  for checkout in "$CHROMIUM_ROOT/src" "$CHROMIUM_ROOT/src.next"; do
    if [[ "$SRC" -ef "$checkout" ]]; then
      registered="$checkout"
      break
    fi
  done
fi
if [[ -n "$requested_site" && -z "$registered" && ( -d "$CHROMIUM_ROOT/src" || -d "$CHROMIUM_ROOT/src.next" ) ]]; then
  echo "CHROMIUM_SRC must select a checkout at the specified CHROMIUM_ROOT." >&2
  exit 1
fi
if [[ -n "$registered" ]]; then
  require_unmounted_chromium_source "$registered"
  lock_chromium_cipd_site shared true android "$registered" "$expected_identity"
  packaging_site="$CHROMIUM_ROOT"
  require_unmounted_chromium_source "$registered"
  if [[ -L "$registered" || ! "$SRC" -ef "$registered" ]]; then
    echo "Registered Android packaging checkout changed: $registered" >&2
    exit 1
  fi
else
  require_unmounted_chromium_source "$SRC"
  if [[ "${SRC##*/}" == src || "${SRC##*/}" == src.next ]] &&
     [[ -e "$source_site/.gclient" || -e "$source_site/.aegis-cipd.lock" ]]; then
    CHROMIUM_ROOT="$source_site" lock_chromium_cipd_site shared true android "$SRC" "$expected_identity"
    packaging_site="$source_site"
    require_unmounted_chromium_source "$SRC"
  fi
fi
# Translate output paths relative to the supplied source into the locked view.
OUT="${OUT_DIR:-$SRC/out/AegisAndroid}"
if [[ -n "$registered" ]]; then
  OUT="$(python3 -ISB - "$OUT" "$requested_src" "$SRC" "$registered" <<'PYTHON'
from pathlib import Path
import sys

# Path removes redundant dots but retains .. for the physical containment check.
out, requested, source, registered = (Path.cwd() / value for value in sys.argv[1:])
for root in (requested, source):
    if out.is_relative_to(root / 'out'):
        out = registered / out.relative_to(root)
        break
print(out)
PYTHON
)"
  SRC="$registered"
fi
snapshot_output=""
if [[ -n "$packaging_site" ]]; then
  selected_output="$OUT"
  OUT="$(python3 -ISB - "$selected_output" "$SRC" <<'PY'
import os
from pathlib import Path
import sys
output = Path(os.path.abspath(sys.argv[1]))
parent = Path(sys.argv[2]) / 'out'
if output == parent or not output.is_relative_to(parent):
    raise SystemExit('Android package OUT_DIR must be a strict child of src/out')
print(output)
PY
)"
fi
# Admit the checkout even when CHROMIUM_SRC names a standalone legacy path.
# The builder-owned record still binds previously published private output.
snapshot_output="$(python3 -ISB - "$ROOT_DIR/scripts/ci" "${packaging_site:-$source_site}" "$SRC" \
  "${selected_output:-$OUT}" "$OUT" "${AEGIS_ANDROID_PRIVATE_BUILD_ROOT:-}" "$packaging_site" "$expected_identity" <<'PY'
from pathlib import Path
import sys
sys.path.insert(0, sys.argv[1])
from android_build_snapshot import private_output_selector, private_packaging_required
from android_apk import decode_site_identity

site, source, selected, output = map(Path, sys.argv[2:6])
if private_packaging_required(site, output, sys.argv[6], source=source,
                              descriptor=8 if sys.argv[7] else None,
                              expected_identity=decode_site_identity(sys.argv[8])):
    print(private_output_selector(site, source, Path.cwd() / selected))
PY
)"
if [[ -n "$snapshot_output" && -z "$packaging_site" ]]; then
  echo 'Use the original Android packaging site and its existing lock.' >&2
  exit 1
fi
resolve_snapshot_paths() {
  local paths
  # Keep trailing newlines for validation and turn NUL bytes into rejected CRs.
  paths="$(
    python3 -B "$ROOT_DIR/scripts/ci/android_build_snapshot.py" --site "$packaging_site" \
      --output "$snapshot_output" --parent "$AEGIS_ANDROID_PRIVATE_BUILD_ROOT" --resolve paths |
      LC_ALL=C tr '\000' '\r' && printf '.'
  )" || return 1
  paths="${paths%.}"
  paths="${paths%$'\n'}"
  if [[ "$paths" != /*$'\n/'* || "$paths" == *$'\n'*$'\n'* || "$paths" == *$'\r'* ]]; then
    echo 'Invalid Android snapshot path response.' >&2
    return 1
  fi
  resolved_source="${paths%%$'\n'*}"
  resolved_output="${paths#*$'\n'}"
}
if [[ -n "$snapshot_output" ]]; then
  if [[ ${#legacy_apk_args[@]} -ne 0 ]]; then
    echo 'Protected Android packaging requires authenticated provenance.' >&2
    exit 1
  fi
  resolve_snapshot_paths
  SRC="$resolved_source"
  OUT="$resolved_output"
fi
if [[ ! -d "$OUT" || -L "$OUT" ]]; then
  echo "Android package OUT_DIR must be an existing real directory: $OUT" >&2
  exit 1
fi
OUT="$(cd -P -- "$OUT" && pwd -P)"
case "$OUT" in
  "$SRC"/out/*) ;;
  *)
    echo "Android package OUT_DIR must be a strict child of $SRC/out" >&2
    exit 1
    ;;
esac
case "$(basename "$OUT" | tr '[:upper:]' '[:lower:]')" in
  aegisandroidinternalalpha|aegisandroidinternalalpha-*|aegisandroidinternaldebug|aegisandroidinternaldebug-*)
    echo "Internal Android Access Options outputs cannot be packaged as GCSA-aegis.apk: $OUT" >&2
    exit 1
    ;;
esac
android_apk_receipt check-output "$SRC" "$OUT"
APK_DIR="$OUT/apks"
APK_SRC="$APK_DIR/ChromePublic.apk"
require_package_source_view() {
  if [[ -n "$snapshot_output" ]]; then
    resolve_snapshot_paths || return 1
    if [[ "$resolved_source" != "$SRC" || "$resolved_output" != "$OUT" ]]; then
      echo 'Android snapshot paths changed during packaging.' >&2
      return 1
    fi
    return 0
  fi
  python3 -ISB - "$ROOT_DIR/scripts/ci" "$SRC" "$OUT" "$packaging_site" "$expected_identity" <<'PY'
from pathlib import Path
import sys
sys.path.insert(0, sys.argv[1])
from android_apk import decode_site_identity, verify_output_paths
from android_cipd import android_build_uses_private_inputs
source, output = map(Path, sys.argv[2:4])
site = source.parent
if android_build_uses_private_inputs(site, source, descriptor=8 if sys.argv[4] else None,
                                     expected_identity=decode_site_identity(sys.argv[5])):
    raise SystemExit('Protected Android packaging requires retained provenance')
verify_output_paths(source, output)
PY
}
require_package_source_view
if [[ ! -d "$APK_DIR" || -L "$APK_DIR" ]] || \
   [[ "$(cd "$APK_DIR" 2>/dev/null && pwd -P)" != "$APK_DIR" ]]; then
  echo "Android APK directory must be a real child of OUT: $APK_DIR" >&2
  exit 1
fi
if [[ ! -f "$APK_SRC" || -L "$APK_SRC" ]]; then
  echo "Missing real APK: $APK_SRC" >&2
  echo "在 Linux 上先：pnpm --filter @gcsa-aegis/browser build:android" >&2
  exit 1
fi

# 在任何 dist 写入前规范化目标，并拒绝指回源码或构建目录的路径。
if [[ -L "$DIST_ROOT" ]]; then
  echo "DIST_DIR must not be a symlink: $DIST_ROOT" >&2
  exit 1
fi
dist_parent="$(dirname "$DIST_ROOT")"
dist_leaf="$(basename "$DIST_ROOT")"
if [[ ! -d "$dist_parent" || -L "$dist_parent" || \
      "$dist_leaf" == "." || "$dist_leaf" == ".." || "$dist_leaf" == "/" ]]; then
  echo "DIST_DIR must have an existing real parent and a safe leaf: $DIST_ROOT" >&2
  exit 1
fi
dist_parent="$(cd "$dist_parent" && pwd -P)"
DIST_ROOT="$dist_parent/$dist_leaf"
if [[ -e "$DIST_ROOT" && ! -d "$DIST_ROOT" ]]; then
  echo "DIST_DIR must be a directory: $DIST_ROOT" >&2
  exit 1
fi
if [[ -d "$DIST_ROOT" ]] && \
   [[ "$(cd "$DIST_ROOT" && pwd -P)" != "$DIST_ROOT" ]]; then
  echo "DIST_DIR resolved unexpectedly: $DIST_ROOT" >&2
  exit 1
fi
require_distribution_path() {
  local -a protected_paths=("$caller_source" "$SRC" "$OUT" "$APK_DIR" "$APK_SRC")
  if [[ -n "$snapshot_output" && -d "$packaging_site/src" ]]; then
    protected_paths+=("$packaging_site/src")
  fi
  python3 -ISB - "$ROOT_DIR/scripts/ci/android_cipd.py" "$DIST_ROOT" "${protected_paths[@]}" <<'PY'
from pathlib import Path
from runpy import run_path
import sys
run_path(sys.argv[1])['require_external_distribution'](*map(Path, sys.argv[2:]))
PY
}
require_distribution_path

APK_NAME="GCSA-aegis-${APP_VERSION}-chromium-${VERSION}-android-arm64.apk"
ALIAS_NAME="GCSA-aegis.apk"
IDENTITY_NAME="GCSA-aegis-${APP_VERSION}-chromium-${VERSION}-android-arm64.build-identity.json"
APK_DST="$DIST_ROOT/$APK_NAME"
APK_ALIAS="$DIST_ROOT/$ALIAS_NAME"
IDENTITY="$DIST_ROOT/$IDENTITY_NAME"
FINAL_OUTPUTS=("$APK_DST" "$APK_ALIAS" "$IDENTITY" "$IDENTITY.sha256")
for output in "${FINAL_OUTPUTS[@]}"; do
  if [[ -e "$output" || -L "$output" ]]; then
    echo "Refusing existing Android package output: $output" >&2
    exit 1
  fi
done

# 先在同一文件系统的私有暂存目录生成产物快照。身份校验失败时，
# dist 和现有文件保持不变；校验通过后再用不覆盖的硬链接发布。
PACKAGE_LOCK="$dist_parent/.aegis-android-package.lock"
if [[ -e "$PACKAGE_LOCK" || -L "$PACKAGE_LOCK" ]] || \
   ! mkdir "$PACKAGE_LOCK" 2>/dev/null; then
  echo "Another Android package operation holds: $PACKAGE_LOCK" >&2
  exit 1
fi
PACKAGE_TMP=""
CREATED_DIST=0
PUBLISHED_SOURCES=()
PUBLISHED_TARGETS=()
cleanup() {
  local rc=$?
  local index
  trap - EXIT
  if [[ "$rc" -ne 0 ]]; then
    for ((index = 0; index < ${#PUBLISHED_TARGETS[@]}; index += 1)); do
      if [[ -e "${PUBLISHED_TARGETS[$index]}" ]] && \
         [[ "${PUBLISHED_SOURCES[$index]}" -ef "${PUBLISHED_TARGETS[$index]}" ]]; then
        rm -f "${PUBLISHED_TARGETS[$index]}"
      fi
    done
    if [[ "$CREATED_DIST" -eq 1 ]]; then
      rmdir "$DIST_ROOT" 2>/dev/null || true
    fi
  fi
  if [[ -n "$PACKAGE_TMP" && -d "$PACKAGE_TMP" && ! -L "$PACKAGE_TMP" ]]; then
    rm -rf "$PACKAGE_TMP"
  fi
  rmdir "$PACKAGE_LOCK" 2>/dev/null || true
  exit "$rc"
}
trap cleanup EXIT

PACKAGE_TMP="$(mktemp -d "$dist_parent/.aegis-android-package.XXXXXX")"
STAGED_ROOT="$PACKAGE_TMP/$dist_leaf"
mkdir "$STAGED_ROOT"
STAGED_APK="$STAGED_ROOT/$APK_NAME"
STAGED_ALIAS="$STAGED_ROOT/$ALIAS_NAME"
STAGED_IDENTITY="$STAGED_ROOT/$IDENTITY_NAME"
cp -p "$APK_SRC" "$STAGED_APK"
if [[ -z "$snapshot_output" ]]; then
  apk_receipt="$(android_apk_receipt verify "$SRC" "$OUT" --staged "$STAGED_APK")"
  if [[ "$apk_receipt" == historical-unbound ]]; then
    echo 'Packaging a historical local APK without a build receipt.' >&2
  else
    echo "Verified local APK build receipt SHA-256 $apk_receipt"
  fi
fi
cp -p "$STAGED_APK" "$STAGED_ALIAS"

identity_args=(
  --phase snapshot
  --output "$STAGED_IDENTITY"
  --out-dir "$OUT"
  --artifact-root "$STAGED_ROOT"
  --artifact "$STAGED_APK"
  --artifact "$STAGED_ALIAS"
)
if [[ -n "$snapshot_output" ]]; then
  identity_args+=(--android-site "$packaging_site" --android-output "$snapshot_output"
    --android-private-root "$AEGIS_ANDROID_PRIVATE_BUILD_ROOT")
elif [[ "${AEGIS_ALLOW_DIRTY_IDENTITY:-0}" == "1" ]]; then
  identity_args+=(--allow-dirty)
fi
CHROMIUM_SRC="$SRC" AEGIS_IDENTITY_TARGET=android node "$ROOT_DIR/scripts/write-build-identity.mjs" "${identity_args[@]}"

require_package_source_view
require_distribution_path

STAGED_OUTPUTS=(
  "$STAGED_APK"
  "$STAGED_ALIAS"
  "$STAGED_IDENTITY"
  "$STAGED_IDENTITY.sha256"
)
for output in "${STAGED_OUTPUTS[@]}"; do
  if [[ ! -f "$output" || -L "$output" ]]; then
    echo "Android package staging output is missing or unsafe: $output" >&2
    exit 1
  fi
done

if [[ ! -d "$DIST_ROOT" ]]; then
  mkdir "$DIST_ROOT"
  CREATED_DIST=1
fi
if [[ -L "$DIST_ROOT" || "$(cd "$DIST_ROOT" && pwd -P)" != "$DIST_ROOT" ]]; then
  echo "DIST_DIR resolved unexpectedly before publish: $DIST_ROOT" >&2
  exit 1
fi
for output in "${FINAL_OUTPUTS[@]}"; do
  if [[ -e "$output" || -L "$output" ]]; then
    echo "Refusing raced Android package output: $output" >&2
    exit 1
  fi
done

publish_file() {
  local source="$1"
  local target="$2"
  if ! ln "$source" "$target"; then
    echo "Failed to publish Android package output without overwrite: $target" >&2
    return 1
  fi
  PUBLISHED_SOURCES+=("$source")
  PUBLISHED_TARGETS+=("$target")
}
for ((index = 0; index < ${#FINAL_OUTPUTS[@]}; index += 1)); do
  publish_file "${STAGED_OUTPUTS[$index]}" "${FINAL_OUTPUTS[$index]}"
done

ls -lh "$APK_DST" "$APK_ALIAS" "$IDENTITY" "$IDENTITY.sha256"
echo "侧载：adb install -r $APK_ALIAS"
echo "包名：com.gcsa.aegis（Play 预留，见 apps/browser/docs/play-store.md）"
