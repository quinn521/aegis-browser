#!/usr/bin/env bash
# Fetch or sync Chromium at the pinned commit.
# 源码位于主仓库之外；读取统一构建资料区配置，不另建旧名称的同级目录。
#
# Bootstraps src from GitHub (not googlesource) to avoid 100MB+ refs/changes ads.
# Uses a shallow tag fetch + retries — full partial clones often drop mid-transfer via proxy.
set -euo pipefail
export GIT_NO_REPLACE_OBJECTS=1
explicit_chromium_root="${CHROMIUM_ROOT:-}"
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/common.sh"

SYNC_ONLY=0
ANDROID_SYNC=0
case "$#:${1:-}" in
  0:) ;;
  1:--sync-only) SYNC_ONLY=1 ;;
  1:--android-sync) ANDROID_SYNC=1 ;;
  *) echo "Usage: fetch-chromium.sh [--sync-only|--android-sync]" >&2; exit 2 ;;
esac

ensure_depot_tools_on_path
configure_git_for_chromium_fetch
export DEPOT_TOOLS_UPDATE="${DEPOT_TOOLS_UPDATE:-0}"
if ! command -v gclient >/dev/null; then
  echo "depot_tools missing — run: pnpm --filter @gcsa-aegis/browser bootstrap"
  exit 1
fi

host_os="$(uname -s)"
if [[ "$ANDROID_SYNC" == 1 ]] &&
   [[ "$host_os" != Linux || -z "$explicit_chromium_root" || ! -f "$CHROMIUM_ROOT/.gclient" ]]; then
  echo "Android sync requires Linux and an explicit CHROMIUM_ROOT with an Android .gclient." >&2
  exit 1
fi
if [[ "$host_os" == Linux && -L "$CHROMIUM_ROOT/src" ]]; then
  echo "Chromium sync requires a real src directory: $CHROMIUM_ROOT/src" >&2
  exit 1
fi
mkdir -p "$CHROMIUM_ROOT"
CHROMIUM_ROOT="$(cd "$CHROMIUM_ROOT" && pwd -P)"
cd "$CHROMIUM_ROOT"

sync_architecture_marker="$CHROMIUM_ROOT/.aegis-android-sync-architecture"
android_checkout=0
sync_worker=""
probe_output=""
starting=1
cancel_status=0

finish_sync() {
  local rc=$?
  trap - EXIT
  trap '' HUP INT TERM
  if [[ -n "$sync_worker" ]]; then
    kill -TERM "$sync_worker" 2>/dev/null || true
    wait "$sync_worker" || true
  fi
  if [[ -n "$probe_output" ]]; then rm -f -- "$probe_output"; fi
  rmdir -- "$source_lock"
  exit "$rc"
}

cancel_sync() {
  if [[ "$cancel_status" == 0 ]]; then cancel_status="$1"; fi
  if [[ "$starting" == 0 ]]; then exit "$cancel_status"; fi
}

read_checkout_profile() {
  python3 -B - "$ROOT_DIR/scripts" "$CHROMIUM_ROOT/src" "$1" <<'PYTHON'
from pathlib import Path
import sys

sys.path.insert(0, sys.argv[1])
from ci.candidate import android_gclient_profile

try:
    source = Path(sys.argv[2])
    config = Path(sys.argv[3])
    profile, _ = android_gclient_profile(source, "x64", require_android=False, selection_only=True, gclient_file=config)
    if profile["checkout_android"]:
        android_gclient_profile(source, "x64", verify_sync=True, gclient_file=config, validate_tools=False)
except (OSError, SyntaxError, TypeError, ValueError) as error:
    sys.exit(f"Cannot classify Chromium .gclient: {error}")
print("android" if profile["checkout_android"] else "desktop")
PYTHON
}

classify_checkout() {
  local config="$CHROMIUM_ROOT/.gclient"
  if [[ -e "$config" || -L "$config" ]]; then
    if [[ ! -f "$config" ]]; then
      echo "Cannot classify Chromium .gclient: expected a regular file." >&2
      return 1
    fi
    read_checkout_profile "$config"
  else
    echo desktop
  fi
}

if [[ "$host_os" != Linux ]]; then
  if [[ -e "$sync_architecture_marker" || -L "$sync_architecture_marker" ]]; then
    echo "Android checkout sync requires Linux." >&2
    exit 1
  fi
  checkout_profile="$(classify_checkout)"
  if [[ "$checkout_profile" == android ]]; then
    echo "Android checkout sync requires Linux." >&2
    exit 1
  fi
fi

if [[ "$host_os" == Linux ]]; then
  source_lock="$CHROMIUM_ROOT/.aegis-ci-lock"
  trap 'cancel_sync 129' HUP
  trap 'cancel_sync 130' INT
  trap 'cancel_sync 143' TERM
  if (trap '' HUP INT TERM; mkdir "$source_lock"); then
    trap finish_sync EXIT
  else
    if [[ "$cancel_status" != 0 ]]; then exit "$cancel_status"; fi
    echo "Another Chromium build or sync holds $source_lock." >&2
    exit 1
  fi
  starting=0
  if [[ "$cancel_status" != 0 ]]; then exit "$cancel_status"; fi
  if [[ -d "$CHROMIUM_ROOT/src" ]]; then
    exec 9< "$CHROMIUM_ROOT/src"
    python3 "$ROOT_DIR/scripts/build_processes.py" --lock-source-fd 9 "$CHROMIUM_ROOT/src"
  fi
  checkout_profile="$(classify_checkout)"
  if [[ "$checkout_profile" == android ]]; then
    if [[ -z "$explicit_chromium_root" ]]; then
      echo "Android sync requires an explicit CHROMIUM_ROOT." >&2
      exit 1
    fi
    src="$CHROMIUM_ROOT/src"
    if [[ -e "$src" ]]; then
      if [[ ! -d "$src" || -L "$src" ]]; then
        echo "Android sync requires a real src directory: $src" >&2
        exit 1
      fi
      existing="$(find "$src" -mindepth 1 -maxdepth 1 -print -quit)"
      if [[ -n "$existing" && "$(git -C "$src" rev-parse --show-toplevel 2>/dev/null)" != "$src" ]]; then
        echo "Android sync requires an independent Git checkout or an empty src directory: $src" >&2
        exit 1
      fi
    fi
    android_checkout=1
  elif [[ "$ANDROID_SYNC" == 1 || -e "$sync_architecture_marker" || -L "$sync_architecture_marker" ]]; then
    echo "Android dependencies require checkout_android in $CHROMIUM_ROOT/.gclient." >&2
    exit 1
  fi
fi

sync_config=.gclient
if [[ "$android_checkout" == 0 && "${GCLIENT_FILE:-.gclient}" != .gclient ]]; then
  sync_config="$GCLIENT_FILE"
  if [[ ! -f "$sync_config" ]]; then
    echo "Selected GCLIENT_FILE does not exist: $sync_config" >&2
    exit 1
  fi
  if [[ "$(read_checkout_profile "$sync_config")" != desktop ]]; then
    echo "Desktop sync requires a desktop GCLIENT_FILE. Configure Android in the dedicated .gclient." >&2
    exit 1
  fi
fi

if [[ "$SYNC_ONLY" == 1 && ! -d "$CHROMIUM_ROOT/src/.git" ]]; then
  echo "No checkout found; refusing --sync-only. Run without the flag first."
  exit 1
fi
if [[ "$android_checkout" == 1 ]]; then
  product_commit="$(git -C "$ROOT_DIR" rev-parse --verify HEAD)"
  android_pin="$(git -C "$ROOT_DIR" show "${product_commit}:./ci-pins/android.json" |
    python3 -c 'import json, re, sys
pin = json.load(sys.stdin)
if not re.fullmatch(r"[0-9a-f]{40}", pin["commit"]):
    sys.exit("Invalid committed Android pin")
print(pin["version"], pin["commit"])')"
  read -r VERSION COMMIT <<< "$android_pin"
else
  COMMIT="$(read_pinned_value "$COMMIT_FILE")"
  VERSION="$(read_pinned_value "$VERSION_FILE")"
fi
sync_runner=()
if [[ "$android_checkout" == 1 ]]; then
  if ! python3 "$ROOT_DIR/scripts/build_processes.py" --check-supervisor; then
    echo "Android sync needs a native Linux Python supervisor. Run from the native shell and set AEGIS_ANDROID_GCLIENT_RUNNER to the x64 QEMU command wrapper." >&2
    exit 1
  fi
  if [[ -n "${AEGIS_ANDROID_GCLIENT_RUNNER:-}" ]]; then
    if [[ "$AEGIS_ANDROID_GCLIENT_RUNNER" != /* || ! -f "$AEGIS_ANDROID_GCLIENT_RUNNER" || ! -x "$AEGIS_ANDROID_GCLIENT_RUNNER" ]]; then
      echo "AEGIS_ANDROID_GCLIENT_RUNNER must be an absolute path to an executable wrapper." >&2
      exit 1
    fi
    sync_runner=("$AEGIS_ANDROID_GCLIENT_RUNNER")
    export AEGIS_VPYTHON_WHEEL_RUNNER="$AEGIS_ANDROID_GCLIENT_RUNNER"
  fi
  export AEGIS_VPYTHON_WHEEL_ARCH=x86_64
  export AEGIS_WHEELHOUSE="${AEGIS_ANDROID_X64_WHEELHOUSE:-$CHROMIUM_ROOT/.aegis-wheels-android-x64}"
  export AEGIS_PYPI_PROXY_PORT="${AEGIS_ANDROID_X64_PYPI_PROXY_PORT:-4174}"
fi
echo "Pinned Chromium $VERSION @ $COMMIT"
echo "Checkout root: $CHROMIUM_ROOT"
echo "src remote: $CHROMIUM_SRC_URL"
if [[ "$android_checkout" == 0 ]]; then
  echo "$CHROMIUM_ROOT" > "$MARKER"
fi
if [[ "$android_checkout" == 0 ]]; then
  # shellcheck disable=SC1091
  source "$ROOT_DIR/scripts/fix-vpython-network.sh"
fi

write_gclient_config() {
  cat > "$CHROMIUM_ROOT/.gclient" <<EOF
solutions = [
  {
    "name": "src",
    "url": "${CHROMIUM_SRC_URL}",
    "managed": False,
    "custom_deps": {},
    "custom_vars": {},
  },
]
EOF
}

wait_before_retry() {
  if [[ "$android_checkout" == 1 ]]; then
    run_native_sync_worker sleep "$1"
  else
    sleep "$1"
  fi
}

git_retry() {
  local attempt=1
  local fetch=(git)
  if [[ "$android_checkout" == 1 ]]; then fetch=(run_native_sync_worker git); fi
  local max="${FETCH_MAX_ATTEMPTS:-8}"
  local delay=5
  while true; do
    echo "→ git fetch (attempt ${attempt}/${max})"
    if "${fetch[@]}" -c http.version=HTTP/1.1 \
      -c http.postBuffer=524288000 \
      -c http.lowSpeedLimit=1000 \
      -c http.lowSpeedTime=120 \
      "$@"; then
      return 0
    fi
    if [[ "$attempt" -ge "$max" ]]; then
      echo "git fetch failed after ${max} attempts"
      return 1
    fi
    echo "retry in ${delay}s..."
    wait_before_retry "$delay"
    attempt=$((attempt + 1))
    delay=$((delay < 120 ? delay * 2 : 120))
  done
}

bootstrap_src_shallow() {
  if [[ "$sync_config" == .gclient && ! -f "$CHROMIUM_ROOT/.gclient" ]]; then
    write_gclient_config
  fi
  local src="$CHROMIUM_ROOT/src"
  if [[ "$host_os" == Linux ]]; then
    if [[ ! -e "$src" ]]; then
      mkdir "$src"
      exec 9< "$src"
      python3 "$ROOT_DIR/scripts/build_processes.py" --lock-source-fd 9 "$src"
    elif [[ ! -d "$src" || -n "$(find "$src" -mindepth 1 -maxdepth 1 -print -quit)" ]]; then
      echo "Cannot bootstrap over a nonempty Linux src directory without Git metadata." >&2
      exit 1
    fi
  else
    rm -rf "$src"
    mkdir -p "$src"
  fi
  cd "$src"
  git init
  git remote add origin "$CHROMIUM_SRC_URL"
  # Shallow tag only — avoids multi-GB full history transfer that dies mid-proxy.
  git_retry fetch --depth 1 --no-tags origin "refs/tags/${VERSION}:refs/tags/${VERSION}"
  git checkout --force "$COMMIT"
  # Confirm pin
  local head
  head="$(git rev-parse HEAD)"
  if [[ "$head" != "$COMMIT" ]]; then
    echo "ERROR: checked out $head, expected $COMMIT"
    exit 1
  fi
  echo "src @ $(git rev-parse --short HEAD) (shallow tag ${VERSION})"
}

update_src_to_pin() {
  cd "$CHROMIUM_ROOT/src"
  if [[ "$sync_config" == .gclient && ! -f "$CHROMIUM_ROOT/.gclient" ]]; then
    write_gclient_config
  fi
  echo "Updating existing checkout to $COMMIT..."
  git remote set-url origin "$CHROMIUM_SRC_URL" || true
  if [[ "$(git rev-parse HEAD 2>/dev/null || true)" == "$COMMIT" ]]; then
    echo "src 已在 ${COMMIT}，跳过 checkout --force（避免冲掉已 rsync 的 v8 等嵌套仓）"
  elif git cat-file -e "${COMMIT}^{commit}" 2>/dev/null; then
    git checkout --force "$COMMIT"
  else
    git_retry fetch --depth 1 --no-tags origin "refs/tags/${VERSION}:refs/tags/${VERSION}" \
      || git_retry fetch --depth 1 origin "$COMMIT"
    git checkout --force "$COMMIT"
  fi
}

if [[ "$android_checkout" == 0 ]]; then
  if [[ ! -d "$CHROMIUM_ROOT/src/.git" ]]; then
    echo "Bootstrapping chromium src (shallow tag ${VERSION})..."
    bootstrap_src_shallow
  else
    update_src_to_pin
  fi
fi

cd "$CHROMIUM_ROOT"
echo "gclient sync to src@$COMMIT (deps still come from googlesource; proxy helps)..."

run_native_sync_worker() {
  starting=1
  if [[ "$cancel_status" != 0 ]]; then exit "$cancel_status"; fi
  python3 "$ROOT_DIR/scripts/build_processes.py" "$@" <&0 &
  sync_worker=$!
  starting=0
  if [[ "$cancel_status" != 0 ]]; then exit "$cancel_status"; fi
  local rc=0
  wait "$sync_worker" || rc=$?
  sync_worker=""
  return "$rc"
}

run_owned_sync_worker() {
  run_native_sync_worker "${sync_runner[@]}" "$@"
}

run_sync_wheel_preparation() {
  # Keep pip and its wrapper owned by the sync operation. The persistent
  # wheel proxy starts separately in the caller after preparation completes.
  AEGIS_FIX_VPYTHON_SOURCE_ONLY=1 run_native_sync_worker "$BASH" -c \
    'source "$1"; prepare_wheels' _ "$ROOT_DIR/scripts/fix-vpython-network.sh"
}

retry_gclient_operation() {
  local operation="$1"
  shift
  local attempt=1
  local max="${GCLIENT_MAX_ATTEMPTS:-6}"
  local delay=15
  while true; do
    echo "→ $operation (attempt ${attempt}/${max})"
    # Reapply the pin fixes after a cold vpython cache is populated.
    # shellcheck disable=SC1091
    source "$ROOT_DIR/scripts/fix-vpython-network.sh"
    if "$@"; then return 0; fi
    if [[ "$attempt" -ge "$max" ]]; then
      echo "$operation failed after ${max} attempts"
      return 1
    fi
    echo "$operation failed; retry in ${delay}s..."
    wait_before_retry "$delay"
    attempt=$((attempt + 1))
    delay=$((delay < 180 ? delay * 2 : 180))
  done
}

probe_gclient_architecture() {
  PATH="$PATH:$gclient_dir" PYTHONDONTWRITEBYTECODE=1 \
    run_owned_sync_worker vpython3 "$gclient_dir/detect_host_arch.py" > "$probe_output"
}

# Chromium 151 的 gperf CIPD 没有 linux-arm64；ARM 主机改拉 linux-amd64，靠 qemu-user 跑。
sync_architecture=""
if [[ "$android_checkout" == 1 ]]; then
  gclient_dir="$(dirname "$(command -v gclient)")"
  probe_output="$source_lock/gclient-architecture"
  retry_gclient_operation 'gclient host probe' probe_gclient_architecture
  sync_architecture="$(cat "$probe_output")"
  rm -f -- "$probe_output"
  probe_output=""
  if [[ "$sync_architecture" != x64 ]]; then
    echo "Android sync requires x64 Linux gclient for the pinned NDK, AAPT2 and JDK. Detected: $sync_architecture" >&2
    exit 1
  fi
  probe_output="$source_lock/sync-inputs"
  run_native_sync_worker python3 -B - "$ROOT_DIR/scripts" "$CHROMIUM_ROOT/src" "$COMMIT" "$CHROMIUM_SRC_URL" > "$probe_output" <<'PYTHON'
from pathlib import Path
import sys
sys.path.insert(0, sys.argv[1])
from ci.candidate import android_gclient_profile, android_sync_configuration_sha256, gclient_repository_url, read_gclient_configuration

src = Path(sys.argv[2])
config = read_gclient_configuration(src.parent / '.gclient')
android_gclient_profile(src, 'x64', verify_sync=True, sync_source=(sys.argv[3], sys.argv[4]), configuration=config)
# An unresolved dynamic URL is handled by gclient itself. Older configurations may use origin.
solution = config['solutions'][0]
print(android_sync_configuration_sha256(src, 'x64', config))
print(gclient_repository_url(solution.get('url', 'origin'), solution.get('protocol_override')) or '')
PYTHON
  sync_inputs="$(cat "$probe_output")"
  rm -f -- "$probe_output"
  probe_output=""
  sync_config_digest="${sync_inputs%%$'\n'*}"
  sync_repository=""
  if [[ "$sync_inputs" == *$'\n'* ]]; then sync_repository="${sync_inputs#*$'\n'}"; fi
  # The probe has succeeded. Invalidate the prior record before changing the checkout.
  rm -f -- "$sync_architecture_marker"
fi
gperf_architecture="$sync_architecture"
if [[ -z "$gperf_architecture" && "$(uname -m)" == aarch64 ]]; then
  gperf_architecture=arm64
fi
set_gperf_variant() {
  local architecture="$1"
  local deps="$CHROMIUM_ROOT/src/DEPS"
  local index_flag
  index_flag="$(python3 - "$deps" "$architecture" <<'PYTHON'
from pathlib import Path
import subprocess
import sys

deps = Path(sys.argv[1])
git = ["git", "-C", str(deps.parent)]
if subprocess.run(git + ["diff", "--cached", "--quiet", "--", "DEPS"]).returncode:
    sys.exit(f"Refusing to change staged Chromium DEPS: {deps}")
committed = subprocess.check_output(git + ["show", "HEAD:DEPS"])
patched = committed.replace(b"infra/3pp/tools/gperf/${{platform}}",
                            b"infra/3pp/tools/gperf/linux-amd64", 1)
current = deps.read_bytes()
if current not in (committed, patched):
    sys.exit(f"Refusing to change local Chromium DEPS edits: {deps}")
desired = patched if sys.argv[2] == "arm64" else committed
if current != desired:
    deps.write_bytes(desired)
print("--skip-worktree" if desired != committed else "--no-skip-worktree")
PYTHON
)"
  git -C "$CHROMIUM_ROOT/src" update-index "$index_flag" -- DEPS
}

if [[ -n "$gperf_architecture" && -f "$CHROMIUM_ROOT/src/DEPS" ]]; then
  set_gperf_variant "$gperf_architecture"
fi

sync_options=(sync --jobs=8 --with_branch_heads --with_tags -D)
if [[ "$android_checkout" == 1 ]]; then
  src="$CHROMIUM_ROOT/src"
  if [[ -n "$sync_repository" && -e "$src/.git" ]] && ! git -C "$src" cat-file -e "${COMMIT}^{commit}" 2>/dev/null; then
    git_retry -C "$src" -c protocol.allow=never -c protocol.https.allow=always -c protocol.http.allow=always \
      -c protocol.ssh.allow=always -c protocol.file.allow=always fetch --depth 1 --no-tags -- "$sync_repository" "$COMMIT"
  fi
  if [[ ! -d "$src" ]]; then
    mkdir "$src"
    exec 9< "$src"
    python3 "$ROOT_DIR/scripts/build_processes.py" --lock-source-fd 9 "$src"
  fi
  retry_gclient_operation 'gclient sync' run_owned_sync_worker gclient sync --gclientfile=.gclient --jobs=8 -D --no-history --revision "src@$COMMIT"
else
  desktop_gclient=(gclient)
  if [[ "$host_os" == Linux ]]; then desktop_gclient=(run_native_sync_worker gclient); fi
  retry_gclient_operation 'gclient sync' "${desktop_gclient[@]}" "${sync_options[@]}" --revision "src@$COMMIT"
fi
if [[ -n "$sync_architecture" ]]; then
  src="$CHROMIUM_ROOT/src"
  if [[ ! -d "$src" || -L "$src" ]] ||
     [[ "$(git -C "$src" rev-parse --show-toplevel HEAD 2>/dev/null)" != "$src"$'\n'"$COMMIT" ]]; then
    echo "Android gclient sync did not produce the independent Chromium checkout at $COMMIT." >&2
    exit 1
  fi
  probe_output="$(mktemp "$source_lock/sync-architecture.XXXXXX")"
  python3 -B - "$ROOT_DIR/scripts" "$src" "$sync_architecture" "$sync_config_digest" "$COMMIT" > "$probe_output" <<'PYTHON'
from pathlib import Path
import os
import sys
sys.path.insert(0, sys.argv[1])
from ci.candidate import android_sync_record

src = Path(sys.argv[2])
if not os.path.samestat(src.lstat(), os.fstat(9)):
    sys.exit("Android sync replaced the locked source directory; repeat the documented sync")
record = android_sync_record(src, sys.argv[3], sys.argv[5])
if record.split()[-1] != sys.argv[4]:
    sys.exit("Android dependency selection changed during sync; repeat the documented sync")
print(record)
PYTHON
  mv -f "$probe_output" "$sync_architecture_marker"
  probe_output=""
  echo "Recorded Android gclient host architecture: $sync_architecture"
fi

echo "Chromium tree ready at $CHROMIUM_ROOT/src"
echo "Next:"
if [[ "$android_checkout" == 1 ]]; then
  printf '  CHROMIUM_ROOT=%q bash apps/browser/scripts/apply-patches.sh --android\n' "$CHROMIUM_ROOT"
  echo "  See apps/browser/docs/android.md for Android build profiles."
else
  echo "  pnpm --filter @gcsa-aegis/browser apply-patches"
  echo "  pnpm --filter @gcsa-aegis/browser build"
fi
