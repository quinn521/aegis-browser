#!/usr/bin/env bash
set -euo pipefail
export GIT_NO_REPLACE_OBJECTS=1
android_patch=0
case "$#:${1:-}" in
  0:) ;;
  1:--android) android_patch=1 ;;
  *) echo "Usage: apply-patches.sh [--android]" >&2; exit 2 ;;
esac

explicit_chromium_root="${CHROMIUM_ROOT:-}"
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/common.sh"

ensure_depot_tools_on_path

if [[ "$android_patch" == 0 ]]; then
  lock_registered_checkout_for_change
fi
SRC="$CHROMIUM_ROOT/src"
PATCH_DIR="${AEGIS_PATCH_DIR:-$ROOT_DIR/patches}"
SERIES="${AEGIS_SERIES_FILE:-$PATCH_DIR/series}"
V8_PATCH_DIR="${AEGIS_V8_PATCH_DIR:-$PATCH_DIR/v8}"
V8_SERIES="${AEGIS_V8_SERIES_FILE:-$V8_PATCH_DIR/series}"
BASE_FILE="${AEGIS_COMMIT_FILE:-$COMMIT_FILE}"

finish_android_patching() {
  local rc=$?
  trap - EXIT
  trap '' HUP INT TERM
  if [[ -n "$patch_worker" ]]; then
    kill -TERM "$patch_worker" 2>/dev/null || true
    wait "$patch_worker" || true
  fi
  if [[ -n "$android_snapshot" ]]; then rm -rf -- "$android_snapshot"; fi
  if [[ -n "$source_lock" ]]; then rmdir -- "$source_lock"; fi
  exit "$rc"
}

cancel_android_patching() {
  if [[ "$cancel_status" == 0 ]]; then cancel_status="$1"; fi
  if [[ "$starting" == 0 ]]; then exit "$cancel_status"; fi
}

apply_patch_file() {
  if [[ "$android_patch" == 0 ]]; then git am --3way "$1"; return; fi
  starting=1
  if [[ "$cancel_status" != 0 ]]; then exit "$cancel_status"; fi
  python3 "$android_snapshot/build_processes.py" git -c core.hooksPath=/dev/null \
    -c core.fsmonitor=false -c commit.gpgSign=false -c 'user.name=Aegis CI' \
    -c user.email=aegis-ci@users.noreply.github.com am --3way "$1" <&0 &
  patch_worker=$!
  starting=0
  if [[ "$cancel_status" != 0 ]]; then exit "$cancel_status"; fi
  local status=0
  wait "$patch_worker" || status=$?
  patch_worker=""
  return "$status"
}

if [[ "$android_patch" == 1 ]]; then
  if [[ -z "$explicit_chromium_root" || ! -d "$SRC" || -L "$SRC" ]]; then
    echo "Android patching requires an explicit CHROMIUM_ROOT with a real src directory." >&2
    exit 1
  fi
  SRC="$(cd "$SRC" && pwd -P)"
  CHROMIUM_ROOT="$(cd "${SRC%/*}" && pwd -P)"
  if [[ "$(git -C "$SRC" rev-parse --show-toplevel 2>/dev/null)" != "$SRC" ]]; then
    echo "Android patching requires a real, independent Chromium checkout at $SRC." >&2
    exit 1
  fi
  v8_path="$SRC/v8"
  if [[ ! -d "$v8_path" || -L "$v8_path" ]] ||
     [[ "$(git -C "$v8_path" rev-parse --show-toplevel 2>/dev/null)" != "$v8_path" ]]; then
    echo "Android patching requires a real, independent V8 checkout at $v8_path." >&2
    exit 1
  fi
  product_commit="$(git -C "$ROOT_DIR" rev-parse --verify HEAD)"
  android_pin="$(git -C "$ROOT_DIR" show "${product_commit}:./ci-pins/android.json" |
    python3 -c 'import json, sys
pin = json.load(sys.stdin)
if pin["patchDirectory"] != "patches-android":
    sys.exit("Android pin must select patches-android.")
print(pin["commit"])')"
  BASE_FILE="$ROOT_DIR/ci-pins/android.json"
  if [[ "$(uname -s)" == Linux ]]; then
    lock_chromium_cipd_site exclusive true android
  fi
  android_snapshot=""
  # Use the same checkout lock as sync, APK compilation and publication.
  # On registered split-account sites, coordination is buildUid-owned; the
  # exclusive FD-8 site lease plus require_unreserved_checkout guard syncUid.
  source_lock="$(python3 -ISB - "$ROOT_DIR/scripts/ci/android_cipd.py" "$CHROMIUM_ROOT" <<'PY'
from pathlib import Path
from runpy import run_path
import sys
guards = run_path(sys.argv[1])
site = Path(sys.argv[2]).resolve(strict=True)
if guards["site_registration"](site, android=True) is None:
    print(guards["candidate_lock_path"](site, android=True))
PY
)"
  cancel_status=0
  starting=1
  patch_worker=""
  trap 'cancel_android_patching 129' HUP
  trap 'cancel_android_patching 130' INT
  trap 'cancel_android_patching 143' TERM
  if [[ -z "$source_lock" ]]; then
    trap finish_android_patching EXIT
  elif (trap '' HUP INT TERM; mkdir "$source_lock"); then
    trap finish_android_patching EXIT
  else
    if [[ "$cancel_status" != 0 ]]; then exit "$cancel_status"; fi
    echo "Another Chromium build or sync holds $source_lock." >&2
    exit 1
  fi
  starting=0
  if [[ "$cancel_status" != 0 ]]; then exit "$cancel_status"; fi
  python3 -ISB - "$ROOT_DIR/scripts/ci/android_cipd.py" "$CHROMIUM_ROOT" "$source_lock" <<'PY'
import os
from pathlib import Path
from runpy import run_path
import sys
guards = run_path(sys.argv[1])
site = Path(sys.argv[2]).resolve(strict=True)
own_lock = Path(sys.argv[3]) if sys.argv[3] else None
for root in guards["site_reservation_roots"](site, android=True):
    candidate_lock = root / ".aegis-ci-lock"
    if own_lock is None and os.path.lexists(candidate_lock):
        raise SystemExit("Another Chromium candidate operation requires its existing checkout lock")
    with os.scandir(root) as markers:
        for marker in markers:
            if marker.name.startswith(guards["RESERVATION_PREFIX"]):
                run_id = marker.name[len(guards["RESERVATION_PREFIX"]):].split("-", 1)[0]
                raise SystemExit(f"Chromium checkout is reserved for Android delivery run {run_id} until retirement")
run_id = guards["legacy_delivery_run"](site / "src/out")
if run_id is not None:
    raise SystemExit(f"Chromium checkout is reserved for Android delivery run {run_id} until retirement")
PY
  android_snapshot="$(mktemp -d "${TMPDIR:-/tmp}/aegis-android-patch-inputs.XXXXXX")"
  android_snapshot="$(cd "$android_snapshot" && pwd -P)"
  PATCH_DIR="$android_snapshot/patches"
  mkdir "$PATCH_DIR"
  git -C "$REPO_ROOT" archive --format=tar "${product_commit}:apps/browser/patches-android" | tar -xf - -C "$PATCH_DIR"
  git -C "$ROOT_DIR" show "${product_commit}:./scripts/build_processes.py" > "$android_snapshot/build_processes.py"
  exec 9< "$SRC"
  python3 "$android_snapshot/build_processes.py" --lock-source-fd 9 "$SRC"
  SERIES="$PATCH_DIR/series"
  V8_PATCH_DIR="$PATCH_DIR/v8"
  V8_SERIES="$V8_PATCH_DIR/series"
  for manifest in "$SERIES" "$V8_SERIES"; do
    if [[ -L "$V8_PATCH_DIR" || -L "$manifest" || ! -s "$manifest" ]] || ! grep -vqE '^[[:space:]]*(#|$)' "$manifest"; then
      echo "Android patching requires populated Chromium and V8 series: $manifest" >&2
      exit 1
    fi
  done
fi

if ! git -C "$SRC" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  echo "Chromium src missing at $SRC — run fetch first."
  exit 1
fi

if [[ "$android_patch" == 1 ]]; then
  base_sha="$android_pin"
else
  base_sha="$(read_pinned_value "$BASE_FILE" 2>/dev/null || true)"
fi
if [[ ! "$base_sha" =~ ^[0-9a-f]{40}$ ]]; then
  echo "Chromium base SHA invalid in $BASE_FILE: ${base_sha:-missing}" >&2
  exit 1
fi
if ! git -C "$SRC" cat-file -e "${base_sha}^{commit}" 2>/dev/null; then
  echo "Chromium checkout does not contain pinned base $base_sha" >&2
  exit 1
fi

dirty_status="$(git -C "$SRC" status --porcelain=v1 --untracked-files=all --ignore-submodules=all)"
if [[ -n "$dirty_status" ]]; then
  echo "Chromium checkout must be clean before applying patches:" >&2
  printf '%s\n' "$dirty_status" >&2
  exit 1
fi

head_sha="$(git -C "$SRC" rev-parse HEAD)"
if [[ "$head_sha" != "$base_sha" ]]; then
  echo "Chromium checkout HEAD must equal pinned base before applying patches." >&2
  echo "  HEAD: $head_sha" >&2
  echo "  base: $base_sha" >&2
  exit 1
fi

if [[ ! -s "$SERIES" ]] || \
   ! grep -vqE '^[[:space:]]*(#|$)' "$SERIES"; then
  echo "No patches listed in patches/series yet — nothing to apply."
  echo "Checkout OK at $SRC"
  exit 0
fi

patch_names=()
while IFS= read -r line; do
  [[ -z "$line" || "$line" =~ ^[[:space:]]*\# ]] && continue
  if [[ "$line" == */* || "$line" == *..* ]]; then
    echo "Unsafe patch path in series: $line" >&2
    exit 1
  fi
  patch_file="$PATCH_DIR/$line"
  if [[ ! -f "$patch_file" || ( "$android_patch" == 1 && -L "$patch_file" ) ]]; then
    echo "Missing patch: $patch_file"
    exit 1
  fi
  patch_names+=("$line")
done < "$SERIES"

v8_patch_names=()
if [[ -s "$V8_SERIES" ]] &&
   grep -vqE '^[[:space:]]*(#|$)' "$V8_SERIES"; then
  while IFS= read -r line; do
    [[ -z "$line" || "$line" =~ ^[[:space:]]*\# ]] && continue
    if [[ "$line" == */* || "$line" == *..* ]]; then
      echo "Unsafe V8 patch path in series: $line" >&2
      exit 1
    fi
    patch_file="$V8_PATCH_DIR/$line"
    if [[ ! -f "$patch_file" || ( "$android_patch" == 1 && -L "$patch_file" ) ]]; then
      echo "Missing V8 patch: $patch_file" >&2
      exit 1
    fi
    v8_patch_names+=("$line")
  done < "$V8_SERIES"
fi

if [[ "${#v8_patch_names[@]}" -gt 0 ]]; then
  V8_SRC="$SRC/v8"
  python3 -ISB - "$ROOT_DIR/scripts/ci/android_cipd.py" "$CHROMIUM_ROOT" <<'PY'
from pathlib import Path
from runpy import run_path
import sys
site = Path(sys.argv[2]).resolve(strict=True)
run_path(sys.argv[1])['require_patch_v8'](site, site / 'src/v8')
PY
  if ! v8_toplevel="$(git -C "$V8_SRC" rev-parse --show-toplevel 2>/dev/null)" || [[ ! "$v8_toplevel" -ef "$V8_SRC" ]]; then
    echo "V8 checkout missing at $V8_SRC — run fetch first." >&2
    exit 1
  fi
  v8_base_sha="$(git -C "$SRC" rev-parse "${base_sha}:v8" 2>/dev/null || true)"
  if [[ ! "$v8_base_sha" =~ ^[0-9a-f]{40}$ ]]; then
    echo "Pinned Chromium base does not contain a valid V8 gitlink." >&2
    exit 1
  fi
  v8_dirty_status="$(git -C "$V8_SRC" status --porcelain=v1 --untracked-files=all)"
  if [[ -n "$v8_dirty_status" ]]; then
    echo "V8 checkout must be clean before applying patches:" >&2
    printf '%s\n' "$v8_dirty_status" >&2
    exit 1
  fi
  v8_head_sha="$(git -C "$V8_SRC" rev-parse HEAD)"
  if [[ "$v8_head_sha" != "$v8_base_sha" ]]; then
    echo "V8 checkout HEAD must equal the V8 gitlink from pinned Chromium base." >&2
    echo "  HEAD: $v8_head_sha" >&2
    echo "  base: $v8_base_sha" >&2
    exit 1
  fi
fi

cd "$SRC"
for line in "${patch_names[@]}"; do
  patch_file="$PATCH_DIR/$line"
  echo "Applying $line"
  if ! apply_patch_file "$patch_file"; then
    echo "Patch failed: $line" >&2
    echo "git am state preserved for inspection or an explicit continue/abort." >&2
    exit 1
  fi
done

if [[ "${#v8_patch_names[@]}" -gt 0 ]]; then
  cd "$V8_SRC"
  for line in "${v8_patch_names[@]}"; do
    patch_file="$V8_PATCH_DIR/$line"
    echo "Applying V8/$line"
    if ! apply_patch_file "$patch_file"; then
      echo "V8 patch failed: $line" >&2
      echo "git am state preserved in the V8 checkout for inspection or an explicit continue/abort." >&2
      exit 1
    fi
  done
fi

echo "Chromium and nested V8 patches applied."
