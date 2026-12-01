#!/usr/bin/env bash
# 把 ChromePublic.apk 拷成可侧载的 GCSA-aegis.apk（包名 com.gcsa.aegis）。
set -euo pipefail
export GIT_NO_REPLACE_OBJECTS=1
if [[ -n "${CHROMIUM_SRC:-}" && -z "${CHROMIUM_ROOT:-}" ]]; then
  CHROMIUM_ROOT="$(dirname "$CHROMIUM_SRC")"
fi
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/common.sh"

SRC="${CHROMIUM_SRC:-$CHROMIUM_ROOT/src}"
OUT="${OUT_DIR:-$SRC/out/AegisAndroid}"
product_commit="$(git -C "$REPO_ROOT" rev-parse --verify HEAD)"
VERSION="$(git -C "$REPO_ROOT" show "${product_commit}:apps/browser/ci-pins/android.json" |
  python3 -B -c 'import json, sys; print(json.load(sys.stdin)["version"])')"
APP_VERSION="${AEGIS_PACKAGE_VERSION:-0.1.0}"
DIST_ROOT="${DIST_DIR:-$ROOT_DIR/dist}"

safe_path_component() {
  local value="$1"
  [[ "$value" =~ ^[0-9A-Za-z][0-9A-Za-z._-]{0,63}$ ]] && \
    [[ "$value" != *..* ]]
}
if ! safe_path_component "$VERSION" || ! safe_path_component "$APP_VERSION"; then
  echo "Unsafe Android package version path component." >&2
  exit 1
fi
if [[ ! -d "$SRC" || -L "$SRC" ]]; then
  echo "Chromium source must be a real directory: $SRC" >&2
  exit 1
fi
SRC="$(cd "$SRC" && pwd -P)"
if [[ ! -d "$OUT" || -L "$OUT" ]]; then
  echo "Android package OUT_DIR must be an existing real directory: $OUT" >&2
  exit 1
fi
OUT="$(cd "$OUT" && pwd -P)"
case "$OUT" in
  "$SRC"/out/*) ;;
  *)
    echo "Android package OUT_DIR must be a strict child of $SRC/out" >&2
    exit 1
    ;;
esac
if [[ "$OUT" != "$SRC/out/AegisAndroid" || -L "$SRC/out" ]]; then
  echo "Default Android packaging requires the canonical out/AegisAndroid directory." >&2
  exit 1
fi

APK_DIR="$OUT/apks"
APK_SRC="$APK_DIR/ChromePublic.apk"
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
paths_overlap() {
  local first="$1"
  local second="$2"
  [[ "$first" == "$second" || "$first" == "$second/"* || \
     "$second" == "$first/"* ]]
}
for protected_path in "$SRC" "$OUT" "$APK_DIR" "$APK_SRC"; do
  if paths_overlap "$DIST_ROOT" "$protected_path"; then
    echo "DIST_DIR must not overlap Chromium source or Android build output: $DIST_ROOT" >&2
    exit 1
  fi
done
PACKAGE_LOCK="$dist_parent/.aegis-android-package.lock"
CHROMIUM_ROOT="$(cd "$CHROMIUM_ROOT" && pwd -P)"
source_lock="$CHROMIUM_ROOT/.aegis-ci-lock"
for lock_path in "$PACKAGE_LOCK" "$source_lock"; do
  if paths_overlap "$DIST_ROOT" "$lock_path" ||
     [[ "$DIST_ROOT" -ef "$lock_path" ||
        ( "$dist_leaf" == "${lock_path##*/}" && "$dist_parent" -ef "${lock_path%/*}" ) ]]; then
    echo "DIST_DIR must not overlap an Android build or package lock: $DIST_ROOT" >&2
    exit 1
  fi
done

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
PACKAGE_TMP=""
BUILD_LOCK=""
SOURCE_LOCK=""
owns_package_lock=0
acquiring_locks=1
cancel_status=0
CREATED_DIST=0
PUBLISHED_SOURCES=()
PUBLISHED_TARGETS=()
cleanup() {
  local rc=$?
  local index
  trap - EXIT
  trap '' HUP INT TERM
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
  if [[ -n "$SOURCE_LOCK" ]]; then
    rmdir "$SOURCE_LOCK" 2>/dev/null || true
  fi
  if [[ "$owns_package_lock" == 1 ]]; then
    rmdir "$PACKAGE_LOCK" 2>/dev/null || true
  fi
  if [[ -n "$BUILD_LOCK" ]]; then
    rmdir "$BUILD_LOCK" 2>/dev/null || true
  fi
  exit "$rc"
}
cancel_package() {
  if [[ "$cancel_status" == 0 ]]; then cancel_status="$1"; fi
  if [[ "$acquiring_locks" == 0 ]]; then exit "$cancel_status"; fi
}
trap cleanup EXIT
trap 'cancel_package 129' HUP
trap 'cancel_package 130' INT
trap 'cancel_package 143' TERM
if (trap '' HUP INT TERM; mkdir "$PACKAGE_LOCK" 2>/dev/null); then
  owns_package_lock=1
else
  if [[ "$cancel_status" != 0 ]]; then exit "$cancel_status"; fi
  echo "Another Android package operation holds: $PACKAGE_LOCK" >&2
  exit 1
fi
if [[ "$cancel_status" != 0 ]]; then exit "$cancel_status"; fi

identity_dir="$OUT/.aegis"
build_manifest="$identity_dir/build-manifest.json"
if [[ -L "$identity_dir" || -L "$build_manifest" || -L "$build_manifest.sha256" ||
      ! -f "$build_manifest" || ! -f "$build_manifest.sha256" ]]; then
  echo "Missing successful default Android APK build identity. Rebuild the default APK." >&2
  exit 1
fi
if (trap '' HUP INT TERM; mkdir "$identity_dir/build.lock"); then
  BUILD_LOCK="$identity_dir/build.lock"
else
  if [[ "$cancel_status" != 0 ]]; then exit "$cancel_status"; fi
  echo "Another Android build or package operation holds $identity_dir/build.lock." >&2
  exit 1
fi
if [[ "$cancel_status" != 0 ]]; then exit "$cancel_status"; fi
if (trap '' HUP INT TERM; mkdir "$source_lock"); then
  SOURCE_LOCK="$source_lock"
else
  if [[ "$cancel_status" != 0 ]]; then exit "$cancel_status"; fi
  echo "Another Chromium build or sync holds $source_lock." >&2
  exit 1
fi
exec 9< "$SRC"
python3 "$ROOT_DIR/scripts/build_processes.py" --lock-source-fd 9 "$SRC"
acquiring_locks=0
if [[ "$cancel_status" != 0 ]]; then exit "$cancel_status"; fi
export AEGIS_IDENTITY_TARGET=android
identity_script="$ROOT_DIR/scripts/write-build-identity.mjs"
build_manifest_sha="$(awk 'NR == 1 { print $1 }' "$build_manifest.sha256")"

stage_parent="$dist_parent"
product_root="$(cd "$REPO_ROOT" && pwd -P)"
if [[ "$dist_parent" == "$product_root" || "$dist_parent" == "$product_root/"* ]]; then
  stage_parent="$dist_parent/.artifacts"
  if paths_overlap "$DIST_ROOT" "$stage_parent"; then
    echo "DIST_DIR must not overlap the Android package staging parent: $stage_parent" >&2
    exit 1
  fi
  if [[ -L "$stage_parent" ]] ||
      ! git -C "$product_root" check-ignore -q "$stage_parent/.aegis-android-package-probe"; then
    echo "Android package staging requires an ignored .artifacts directory: $stage_parent" >&2
    exit 1
  fi
  mkdir -p "$stage_parent"
fi
PACKAGE_TMP="$(mktemp -d "$stage_parent/.aegis-android-package.XXXXXX")"
STAGED_ROOT="$PACKAGE_TMP/$dist_leaf"
mkdir "$STAGED_ROOT"
STAGED_APK="$STAGED_ROOT/$APK_NAME"
STAGED_ALIAS="$STAGED_ROOT/$ALIAS_NAME"
STAGED_IDENTITY="$STAGED_ROOT/$IDENTITY_NAME"
cp -p "$APK_SRC" "$STAGED_APK"
cp -p "$STAGED_APK" "$STAGED_ALIAS"
if ! cmp -s "$APK_SRC" "$STAGED_APK"; then
  echo "Android APK changed while staging." >&2
  exit 1
fi

identity_args=(
  --phase snapshot
  --output "$STAGED_IDENTITY"
  --out-dir "$OUT"
  --artifact-root "$STAGED_ROOT"
  --artifact "$STAGED_APK"
  --artifact "$STAGED_ALIAS"
  --parent-manifest "$build_manifest"
  --parent-manifest-sha256 "$build_manifest_sha"
)
if [[ "${AEGIS_ALLOW_DIRTY_IDENTITY:-0}" == "1" ]]; then
  identity_args+=(--allow-dirty)
fi
node "$identity_script" "${identity_args[@]}"
if [[ "$(git -C "$REPO_ROOT" rev-parse --verify HEAD)" != "$product_commit" ]]; then
  echo "Product commit changed while staging the Android package." >&2
  exit 1
fi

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
  PUBLISHED_SOURCES+=("$source")
  PUBLISHED_TARGETS+=("$target")
  if ! ln "$source" "$target"; then
    echo "Failed to publish Android package output without overwrite: $target" >&2
    return 1
  fi
}
for ((index = 0; index < ${#FINAL_OUTPUTS[@]}; index += 1)); do
  publish_file "${STAGED_OUTPUTS[$index]}" "${FINAL_OUTPUTS[$index]}"
done

ls -lh "$APK_DST" "$APK_ALIAS" "$IDENTITY" "$IDENTITY.sha256"
echo "侧载：adb install -r $APK_ALIAS"
echo "包名：com.gcsa.aegis（Play 预留，见 apps/browser/docs/play-store.md）"
