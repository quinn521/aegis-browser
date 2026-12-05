#!/usr/bin/env bash
# Fetch or sync Chromium at the pinned commit.
# 源码位于主仓库之外；读取统一构建资料区配置，不另建旧名称的同级目录。
#
# Bootstraps src from GitHub (not googlesource) to avoid 100MB+ refs/changes ads.
# Uses a shallow tag fetch + retries — full partial clones often drop mid-transfer via proxy.
set -euo pipefail
# common.sh exports the resolved root even when the caller relies on discovery.
requested_chromium_root="${CHROMIUM_ROOT:-}"
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/common.sh"

SYNC_ONLY=0
if [[ "${1:-}" == "--sync-only" ]]; then
  SYNC_ONLY=1
fi

host_os="$(uname -s)"
if [[ "$host_os" == Linux ]]; then
  host_arch="$(linux_host_architecture)"
  # Keep launchers already selected through PATH ahead of the fallback tools.
  ensure_depot_tools_on_path --append
else
  ensure_depot_tools_on_path
fi
configure_git_for_chromium_fetch
export DEPOT_TOOLS_UPDATE="${DEPOT_TOOLS_UPDATE:-0}"

if ! command -v gclient >/dev/null; then
  echo "depot_tools missing — run: pnpm --filter @gcsa-aegis/browser bootstrap"
  exit 1
fi

case "${AEGIS_ANDROID_GCLIENT_RUNNER:-}" in
  /*) ;;
  */*) export AEGIS_ANDROID_GCLIENT_RUNNER="$PWD/$AEGIS_ANDROID_GCLIENT_RUNNER" ;;
esac
mkdir -p "$CHROMIUM_ROOT"
cd -P -- "$CHROMIUM_ROOT"
CHROMIUM_ROOT="$PWD"
if [[ "$host_os" == Linux ]]; then
  CHROMIUM_ROOT=. lock_chromium_checkout_for_change generic
fi

src_open=0
src_path=src
open_src() {
  if [[ -L src || ! -d src ]]; then
    echo "Chromium sync requires a real src directory." >&2
    return 1
  fi
  if [[ "$host_os" == Linux ]]; then
    require_unmounted_chromium_source "$CHROMIUM_ROOT/src" || return 1
  fi
  exec 9<src
  src_open=1
  # A Linux child can enter the held directory even after a concurrent rename.
  if [[ -d /proc/self/fd/9 ]]; then src_path=/proc/self/fd/9; fi
}
if [[ -e src || -L src ]]; then open_src; fi

# Check both the published names and the objects used by the active operation.
# An absent default config is recorded until this process creates it exclusively.
config_state=""
solution_names="[]"
track_default=0
vpython_ready=0
site_state() {
  python3 -ISB - "$CHROMIUM_ROOT" "$host_os" "$src_open" "$config_name" "$track_default" \
    "$ROOT_DIR/scripts/ci/android_cipd.py" "$solution_names" "$site_scope" <<'PYTHON'
import hashlib, json, os, stat, sys
from pathlib import Path
from runpy import run_path

root, host, src_open, selected, track_default, guard, solutions, scope = sys.argv[1:]
try:
    if not os.path.samefile(".", root) or (host == "Linux" and
            not os.path.samestat(os.fstat(8), os.lstat(".aegis-cipd.lock"))):
        sys.exit("Chromium site or sync lock was replaced; stopping sync")
    if src_open == "1":
        if not os.path.samestat(os.fstat(9), os.lstat("src")):
            sys.exit("Chromium src directory was replaced; stopping sync")
    elif os.path.lexists("src"):
        sys.exit("Chromium src directory appeared during sync")
    checks = run_path(guard)
    site = Path(root)
    checks["require_sync_solutions"](site, json.loads(solutions))
    if host == "Linux":
        android = scope == "android"
        checks["check_site_lock"](site, 8, android=android)
        checks["require_writable_site"](site)
        checks["require_unreserved_checkout"](site, android=android)
except FileNotFoundError:
    sys.exit("Chromium site, lock or src disappeared during sync")
for name in ([selected, ".gclient"] if track_default == "1" else [selected]):
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NONBLOCK)
    except FileNotFoundError:
        if os.path.lexists(name):
            sys.exit("Dangling gclient configuration")
        if name == selected and name != ".gclient":
            sys.exit("Selected gclient configuration changed during sync: file is missing")
        print("absent")
    else:
        with os.fdopen(fd, "rb") as config:
            entry = os.fstat(fd)
            if not stat.S_ISREG(entry.st_mode):
                sys.exit("Expected a regular gclient configuration")
            digest = hashlib.sha256(config.read()).hexdigest()
            if not os.path.samestat(entry, os.stat(name)) or entry.st_ctime_ns != os.fstat(fd).st_ctime_ns:
                sys.exit("Gclient configuration changed while reading")
            print(entry.st_dev, entry.st_ino, entry.st_ctime_ns, digest)
PYTHON
}

require_current_site() {
  local current
  current="$(site_state)" || return 1
  if [[ "$current" != "$config_state" ]]; then
    echo "Selected gclient configuration changed during sync." >&2
    return 1
  fi
}

default_gclient_config() {
  local url
  url="$(python3 -ISB -c 'import sys; print(repr(sys.argv[1]))' "$CHROMIUM_SRC_URL")" || return 1
  cat <<EOF
solutions = [
  {
    "name": "src",
    "url": $url,
    "managed": False,
    "custom_deps": {},
    "custom_vars": {},
  },
]
EOF
}

publish_default_gclient_config() {
  python3 -ISB -c '
from hashlib import sha256
import os, sys

data = os.fsencode(sys.argv[1] + "\n")
with open(".gclient", "xb") as stream:
    entry = os.fstat(stream.fileno())
    stream.write(data)
current = os.lstat(".gclient")
if not os.path.samestat(entry, current):
    sys.exit("Generated gclient configuration changed during sync")
print(current.st_dev, current.st_ino, current.st_ctime_ns, sha256(data).hexdigest())
' "$default_config"
}

git_retry() {
  local attempt=1
  local max="${FETCH_MAX_ATTEMPTS:-8}"
  local delay=5
  while true; do
    require_current_site || return 1
    echo "→ git $*  (attempt ${attempt}/${max})"
    if git -c http.version=HTTP/1.1 \
      -c http.postBuffer=524288000 \
      -c http.lowSpeedLimit=1000 \
      -c http.lowSpeedTime=120 \
      "$@"; then
      return 0
    fi
    if [[ "$attempt" -ge "$max" ]]; then
      echo "git failed after ${max} attempts: $*"
      return 1
    fi
    echo "retry in ${delay}s..."
    sleep "$delay"
    attempt=$((attempt + 1))
    delay=$((delay < 120 ? delay * 2 : 120))
  done
}

bootstrap_src_shallow() {
  if [[ -L src || ( -d src &&
        -n "$(find src -mindepth 1 -maxdepth 1 -print -quit)" ) ]]; then
    echo "Refusing to bootstrap over an existing Chromium src directory." >&2
    return 1
  fi
  if [[ "$src_open" == 0 ]]; then
    mkdir -- src
    open_src
  fi
  require_current_site
  git -C "$src_path" init
  git -C "$src_path" remote add origin "$CHROMIUM_SRC_URL"
  # Shallow tag only — avoids multi-GB full history transfer that dies mid-proxy.
  git_retry -C "$src_path" fetch --depth 1 --no-tags origin "refs/tags/${VERSION}:refs/tags/${VERSION}"
  git -C "$src_path" checkout --force "$COMMIT"
  # Confirm pin
  local head
  head="$(git -C "$src_path" rev-parse HEAD)"
  if [[ "$head" != "$COMMIT" ]]; then
    echo "ERROR: checked out $head, expected $COMMIT"
    exit 1
  fi
  echo "src @ $(git -C "$src_path" rev-parse --short HEAD) (shallow tag ${VERSION})"
}

prepare_linux_deps() {
  local index_flag
  index_flag="$(python3 -ISB - "$src_path" "$1" <<'PYTHON'
from pathlib import Path
import os
import subprocess
import sys

os.chdir(sys.argv[1])
deps = Path("DEPS")
git = ["git"]
if deps.is_symlink() or subprocess.run(git + ["diff", "--cached", "--quiet", "--", "DEPS"]).returncode:
    sys.exit(f"Refusing to update a symlink or staged DEPS file: {deps}")
committed = subprocess.check_output(git + ["show", "HEAD:DEPS"])
legacy = committed.replace(b"infra/3pp/tools/gperf/${{platform}}",
                           b"infra/3pp/tools/gperf/linux-amd64", 1)
if not deps.is_file():
    sys.exit(f"Refusing to sync with a missing Chromium DEPS file: {deps}")
mode = subprocess.check_output(git + ["ls-tree", "HEAD", "--", "DEPS"]).split()[0]
if bool(deps.stat().st_mode & 0o100) != (mode == b"100755"):
    sys.exit(f"Refusing to change local Chromium DEPS mode: {deps}")
current = deps.read_bytes()
if current not in (committed, legacy):
    sys.exit(f"Refusing to change local Chromium DEPS edits: {deps}")
wanted = legacy if sys.argv[2] == "arm64" else committed
if current != wanted:
    if deps.stat().st_nlink != 1:
        sys.exit(f"Refusing to rewrite a shared Chromium DEPS file: {deps}")
    deps.write_bytes(wanted)
print("--skip-worktree" if wanted != committed else "--no-skip-worktree")
PYTHON
)"
  git -C "$src_path" update-index --no-assume-unchanged -- DEPS
  git -C "$src_path" update-index "$index_flag" -- DEPS
}

update_src_to_pin() {
  echo "Updating existing checkout to $COMMIT..."
  local current
  current="$(git -C "$src_path" rev-parse --verify HEAD 2>/dev/null || true)"
  if [[ -n "$current" && "$current" != "$COMMIT" ]]; then
    local readonly_git=(env GIT_OPTIONAL_LOCKS=0 GIT_NO_LAZY_FETCH=1 GIT_ALLOW_PROTOCOL= git -C "$src_path")
    local paths=(.)
    if [[ -n "$tool_arch" ]]; then paths+=(':(exclude)DEPS'); fi
    if ! "${readonly_git[@]}" diff --quiet --cached --ignore-submodules=none -- "${paths[@]}"; then
      echo "Refusing to switch Chromium revisions with local changes in src." >&2
      return 1
    fi
    if ! "${readonly_git[@]}" diff --quiet --ignore-submodules=none -- v8; then
      python3 -ISB - "$ROOT_DIR/scripts/ci/candidate.py" "$src_path" "$profile" "$COMMIT" <<'PYTHON' || return 1
from pathlib import Path
from runpy import run_path
import sys
checks = run_path(sys.argv[1])
source = Path(sys.argv[2]).resolve(strict=True)
browser = checks['BROWSER']
verify = checks['verify_sync_v8']
profiles = ('patches-android', 'patches') if sys.argv[3] == 'android' else ('patches', 'patches-android')
# The gclient profile orders the search. Both outgoing trees must match a
# single committed profile before the incoming pin can change the checkout.
try:
    verify(source, browser / profiles[0], sys.argv[4])
except ValueError as error:
    if str(error) != 'Refusing to sync Chromium/V8 without an authenticated outgoing patch series':
        raise
    verify(source, browser / profiles[1], sys.argv[4])
PYTHON
      paths+=(':(exclude)v8')
    fi
    if ! "${readonly_git[@]}" diff --quiet -- "${paths[@]}"; then
      echo "Refusing to switch Chromium revisions with local changes in src." >&2
      return 1
    fi
    require_current_site || return 1
    # Check against the old HEAD while local changes are still observable.
    # Restore only the known gperf substitution before switching revisions.
    if [[ -n "$tool_arch" ]]; then prepare_linux_deps x64; fi
  fi
  git -C "$src_path" remote set-url origin "$CHROMIUM_SRC_URL" || true
  if [[ "$current" == "$COMMIT" ]]; then
    echo "src already at $COMMIT"
    return 0
  fi
  if ! git -C "$src_path" cat-file -e "${COMMIT}^{commit}" 2>/dev/null; then
    git_retry -C "$src_path" fetch --depth 1 --no-tags origin "refs/tags/${VERSION}:refs/tags/${VERSION}" \
      || git_retry -C "$src_path" fetch --depth 1 origin "$COMMIT"
  fi
  git -C "$src_path" checkout --detach "$COMMIT"
}

run_gclient_with_retries() {
  local operation="$1"
  shift
  local attempt=1
  local max="${GCLIENT_MAX_ATTEMPTS:-6}"
  local delay=15
  while true; do
    require_current_site || return 1
    printf '→ %s (attempt %s/%s)\n' "$operation" "$attempt" "$max" >&2
    if (( attempt == 1 || ! vpython_ready )) || prepare_vpython_network >&2; then
      if "$@"; then return 0; fi
    fi
    if [[ "$attempt" -ge "$max" ]]; then
      echo "$operation failed after ${max} attempts" >&2
      return 1
    fi
    echo "$operation failed; retry in ${delay}s..." >&2
    sleep "$delay"
    attempt=$((attempt + 1))
    delay=$((delay < 180 ? delay * 2 : 180))
  done
}

capture_probe_output() {
  local status=0
  probe_result="$("$@")" || status=$?
  if (( status != 0 )); then
    if [[ -n "$probe_result" ]]; then printf '%s\n' "$probe_result" >&2; fi
    return "$status"
  fi
}

prepare_vpython_network() {
  # Retry provisioning after a failed bootstrap creates the requirements cache.
  # The independent wheel proxy must not keep the Chromium site open.
  # shellcheck disable=SC1091
  source "$ROOT_DIR/scripts/fix-vpython-network.sh" 8>&- 9>&-
}

run_sync_tool() {
  if [[ "$host_os" == Linux && -n "${AEGIS_ANDROID_GCLIENT_RUNNER:-}" ]]; then
    "$AEGIS_ANDROID_GCLIENT_RUNNER" "$@"
  else
    "$@"
  fi
}

select_sync_depot_tools() {
  # An architecture shim may precede the backing installation on PATH.
  # Resolve the first complete installation once for all gclient operations.
  local selected
  selected="$(python3 -ISB - <<'PYTHON'
import os
from pathlib import Path
import sys

for entry in os.get_exec_path():
    launcher = Path(entry) / 'gclient'
    if not launcher.is_file() or not os.access(launcher, os.X_OK):
        continue
    root = launcher.resolve(strict=True).parent
    if all((root / name).is_file() for name in ('gclient.py', 'detect_host_arch.py', 'vpython.toml')):
        print(root)
        break
else:
    sys.exit('No complete depot_tools installation for gclient on PATH or in DEPOT_TOOLS_DIR')
PYTHON
)" || return
  export DEPOT_TOOLS_DIR="$selected"
}

run_site_gclient() {
  run_sync_tool vpython3 -vpython-spec "$DEPOT_TOOLS_DIR/vpython.toml" -I -B \
    "$ROOT_DIR/scripts/ci/gclient_sync.py" "$DEPOT_TOOLS_DIR" "$tool_arch" "$@"
}

probe_gclient_architecture() (
  local probe
  probe="$(mktemp -d "${TMPDIR:-/tmp}/aegis-gclient-host.XXXXXX")" || return
  trap 'rm -f -- "$probe/.gclient" "$probe/DEPS"; rmdir -- "$probe"' EXIT
  write_gclient_host_probe "$probe" || return
  cd "$probe" || return
  # Evaluate Chromium's host_cpu with the same gclient launcher used for sync.
  GCLIENT_FILE=.gclient run_site_gclient getdep --var=aegis_sync_host
)

probe_site_config() (
  if [[ -n "$default_config" ]]; then
    # Classify the generated default without writing inside the checkout.
    local probe
    probe="$(mktemp -d "${TMPDIR:-/tmp}/aegis-gclient-config.XXXXXX")" || return
    trap 'rm -f -- "$probe/.gclient"; rmdir -- "$probe"' EXIT
    cd "$probe" || return
    printf '%s\n' "$default_config" > .gclient || return
  fi
  GCLIENT_FILE="$1" run_site_gclient getconfig
)

read_sync_profile() {
  # Pin selection and sync read this file separately. Both evaluations must
  # depend only on the bytes that site_state checks under the lease.
  python3 -ISB - "$1" "$default_config" <<'PYTHON' || return 1
import ast
import sys
from pathlib import Path

tree = ast.parse(sys.argv[2] or Path(sys.argv[1]).read_bytes())
data = (ast.Constant, ast.Tuple, ast.List, ast.Dict, ast.Load, ast.BinOp, ast.Add, ast.Mod)
for stmt in tree.body:
    if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, str):
        continue
    if not (isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name)
            and stmt.targets[0].id not in ("Str", "Var")):
        sys.exit("Automatic Chromium pin selection requires a data-only gclient configuration")
    for node in ast.walk(stmt.value):
        if isinstance(node, data):
            continue
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ("Str", "Var"):
            if len(node.args) == 1 and isinstance(node.args[0], ast.Constant) and not node.keywords:
                continue
        if isinstance(node, ast.Name) and node.id in ("Str", "Var"):
            continue
        sys.exit("Automatic Chromium pin selection requires a data-only gclient configuration")
PYTHON
  run_gclient_with_retries 'gclient config probe' capture_probe_output probe_site_config "$1" || return 1
  local result
  result="$(python3 -ISB -c '
import json, re, sys
from pathlib import Path
config = json.load(sys.stdin)
target_os = config.get("target_os", [])
target_cpu = config.get("target_cpu", [])
for field, values in (("target_os", target_os), ("target_cpu", target_cpu)):
    if not isinstance(values, list) or not all(isinstance(value, str) for value in values):
        sys.exit(f"Expected an array of strings for gclient {field}")
default = "android" in target_os
linux = not config.get("target_os_only") or bool({"linux", "unix"}.intersection(target_os))
x64 = not config.get("target_cpu_only") or "x64" in target_cpu
solutions = config.get("solutions", [])
if sum(solution["name"] == "src" for solution in solutions) != 1:
    sys.exit("Selected gclient configuration must contain exactly one src solution")
names = [solution["name"] for solution in solutions]
normalized = set()
existing = set()
for name in names:
    path = Path(name)
    if not path.parts or path.is_absolute() or ".." in path.parts:
        sys.exit("Every gclient solution must be inside the registered Chromium site")
    if path in normalized:
        sys.exit("Duplicate gclient solution destination")
    normalized.add(path)
    if path.is_dir():
        entry = path.stat()
        identity = (entry.st_dev, entry.st_ino)
        if identity in existing:
            sys.exit("Duplicate gclient solution destination")
        existing.add(identity)
if any(solution.get("deps_file", "DEPS") != "DEPS" for solution in solutions):
    sys.exit("Automatic Chromium pin selection requires the canonical DEPS file for each solution")
src = next(solution for solution in solutions if solution["name"] == "src")
if sys.argv[1]:
    url = src.get("url")
    if not isinstance(url, str) or not url:
        sys.exit("Selected src solution must specify a repository URL")
    protocol = src.get("protocol_override")
    # gclient changes schemes on remote URLs only. Local mirrors keep their URL.
    if protocol and not url.startswith("file://"):
        url = re.sub(r"^[a-z]+(?=://)", lambda _: protocol, url)
    # Dependency._OverrideUrl applies custom_deps after protocol_override.
    url = (src.get("custom_deps") or {}).get("src", url)
    if not isinstance(url, str) or not url:
        sys.exit("The effective gclient src solution must specify a repository URL")
    # gclient_utils.SplitUrlRevision keeps SSH user names and strips the
    # solution revision. The explicit src@ product pin applies in both modes.
    if url.startswith("ssh:"):
        match = re.fullmatch(r"(ssh://(?:[-.\w]+@)?[-\w:.]+/[-~\w./]+)(?:@.+)?", url)
        if not match:
            sys.exit("Unsupported SSH src solution URL")
        url = match[1]
    else:
        repository, separator, _ = url.rpartition("@")
        if separator and not (re.match(r"^\w+@", url) and "@" not in repository):
            url = repository
    if url.rstrip("/") != sys.argv[1].rstrip("/"):
        sys.exit("Set CHROMIUM_SRC_URL to the effective src repository URL before syncing")
profile = "desktop"
for solution in solutions:
    variables = solution.get("custom_vars") or {}
    selected = variables.get("checkout_android", default)
    if not isinstance(selected, bool) and selected not in ("True", "False"):
        sys.exit("Unsupported gclient checkout_android value")
    if selected is True or selected == "True":
        if solution.get("name") == "src":
            if variables.get("host_cpu", "x64") != "x64" or variables.get("host_os", "linux") != "linux":
                sys.exit("Android src requires effective host_cpu=x64 and host_os=linux")
            for name, enabled in (("checkout_linux", linux), ("checkout_x64", x64), ("non_git_source", True)):
                value = variables.get(name, enabled)
                if value is not True and value != "True":
                    sys.exit(f"Android src requires {name}=true")
            profile = "android"
            break
        profile = "android-sibling"
# gclient_sync.guard_dependencies() treats an android target_os entry as an
# Android sync even when src disables checkout_android. Classify it the same
# way here, before fetch changes HEAD, DEPS or the index.
if profile == "desktop" and default:
    profile = "android-target"
# A sibling can enable Android in its own DEPS, including on its first
# checkout. Classify multi-solution graphs with the x64 Android toolchain.
if profile == "desktop" and len(solutions) > 1 and sys.argv[2] == "arm64":
    profile = "unclassified-sibling"
paths = list(names)
for solution in solutions:
    paths.extend(name for name, url in (solution.get("custom_deps") or {}).items() if url)
print(json.dumps(paths))
print(profile)
' "${2:-}" "$tool_arch" <<< "$probe_result")" || return 1
  sync_profile="${result##*$'\n'}"
  if [[ "$1" == "$config_name" ]]; then solution_names="${result%%$'\n'*}"; fi
}

sync_checkout() {
  require_current_site || return
  GCLIENT_FILE="$config_name" PYTHONDONTWRITEBYTECODE=1 run_site_gclient sync \
    --jobs=8 --with_branch_heads --with_tags -D --revision "src@$COMMIT"
}

run_fetch() {

  if [[ "$SYNC_ONLY" -eq 1 && ! -d src/.git ]]; then
    echo "No checkout found; refusing --sync-only. Run without the flag first."
    exit 1
  fi

  # gclient searches parent directories when its selected file is absent.
  # Bootstrap only the default configuration, inside the locked site.
  local config_name="${GCLIENT_FILE-.gclient}"
  local default_config="" site_scope=generic
  case "$config_name" in
    ''|.|..|*/*) echo "GCLIENT_FILE must name a configuration file in $CHROMIUM_ROOT" >&2; return 1 ;;
  esac
  local site_config="./$config_name"
  if [[ ! -f "$site_config" && ( "$config_name" != .gclient || -e "$site_config" || -L "$site_config" ) ]]; then
    echo "Missing or invalid gclient configuration: $site_config" >&2
    return 1
  fi

  config_state="$(site_state)"
  select_sync_depot_tools

  # CIPD is independent of vpython and can select the wheel architecture first.
  # Keep the retry loop in this shell. Wheel setup may replace the proxy and
  # export a new endpoint for every later probe and the mutating sync.
  local tool_arch="" expected_arch gperf_package profile=desktop probe_result sync_profile
  if [[ "$host_os" == Linux ]]; then
    run_gclient_with_retries 'CIPD platform probe' capture_probe_output \
      run_sync_tool cipd expand-package-name 'infra/3pp/tools/gperf/${platform}'
    gperf_package="$probe_result"
    case "$host_arch:$gperf_package" in
      *:infra/3pp/tools/gperf/linux-amd64)
        expected_arch=x64
        export AEGIS_VPYTHON_WHEEL_ARCH=x86_64
        export AEGIS_WHEELHOUSE="${AEGIS_ANDROID_X64_WHEELHOUSE:-${AEGIS_WHEELHOUSE:-$CHROMIUM_ROOT/.aegis-wheels-android-x64}}"
        export AEGIS_PYPI_PROXY_PORT="${AEGIS_ANDROID_X64_PYPI_PROXY_PORT:-${AEGIS_PYPI_PROXY_PORT:-}}"
        ;;
      aarch64:infra/3pp/tools/gperf/linux-arm64)
        expected_arch=arm64
        export AEGIS_VPYTHON_WHEEL_ARCH=aarch64
        export AEGIS_WHEELHOUSE="${AEGIS_WHEELHOUSE:-$CHROMIUM_ROOT/.aegis-wheels-linux-arm64}"
        ;;
      *)
        echo "Unsupported CIPD platform for this Linux host: $host_arch / $gperf_package" >&2
        return 1
        ;;
    esac
  fi
  run_gclient_with_retries 'vpython wheel setup' prepare_vpython_network >&2
  vpython_ready=1
  if [[ "$host_os" == Linux ]]; then
    run_gclient_with_retries 'gclient host probe' capture_probe_output probe_gclient_architecture
    tool_arch="$probe_result"
    if [[ "$tool_arch" != x64 && "$tool_arch" != arm64 ]]; then
      echo "Chromium sync requires a 64-bit x64 or ARM64 gclient runtime: $tool_arch" >&2
      return 1
    fi
    if [[ "$tool_arch" != "$expected_arch" ]]; then
      echo "gclient vpython and CIPD must use the same Linux architecture: $tool_arch / $gperf_package" >&2
      return 1
    fi
  fi
  require_current_site
  if [[ "$tool_arch" == arm64 && "$config_name" != .gclient ]]; then
    track_default=1
    local combined_state
    combined_state="$(site_state)"
    if [[ "${combined_state%%$'\n'*}" != "$config_state" ]]; then
      echo "Selected gclient configuration changed during sync." >&2
      return 1
    fi
    config_state="$combined_state"
  fi
  if [[ "$config_state" == absent ]]; then
    default_config="$(default_gclient_config)"
  fi
  read_sync_profile "$config_name" "$CHROMIUM_SRC_URL"
  profile="$sync_profile"
  if [[ "$host_os" == Linux ]]; then
    if [[ "$tool_arch" == arm64 ]]; then
      require_current_site
      local site_profile="$profile"
      if [[ "$config_name" != .gclient && -f .gclient ]]; then
        read_sync_profile .gclient
        site_profile="$sync_profile"
      fi
      if [[ "$profile" != desktop || "$site_profile" != desktop ]]; then
        echo "Android sync requires Linux x64 gclient and CIPD; select the x64 launchers before syncing." >&2
        return 1
      fi
    fi
    if [[ "$profile" != desktop ]]; then
      # Revalidate the original lease with Android policy before any writes.
      site_scope=android
    fi
  elif [[ "$profile" != desktop ]]; then
    echo "Android sync requires Linux." >&2
    return 1
  fi
  require_current_site

  if [[ "$profile" == android ]]; then
    local pin
    pin="$(git -C "$ROOT_DIR" show HEAD:./ci-pins/android.json | python3 -ISB -c '
import json, re, sys
pin = json.load(sys.stdin)
if not re.fullmatch(r"[0-9]+(?:\.[0-9]+){3}", pin["version"]) or not re.fullmatch("[0-9a-f]{40}", pin["commit"]):
    sys.exit("Invalid committed Android Chromium pin")
print(pin["version"], pin["commit"])
')"
    read -r VERSION COMMIT <<< "$pin"
  else
    VERSION="$(read_pinned_value "$VERSION_FILE")"
    COMMIT="$(read_pinned_value "$COMMIT_FILE")"
  fi
  echo "Pinned Chromium $VERSION @ $COMMIT"
  echo "Checkout root: $CHROMIUM_ROOT"
  echo "src remote: $CHROMIUM_SRC_URL"
  require_current_site
  python3 -ISB - "$ROOT_DIR/scripts/ci/android_cipd.py" "$solution_names" "$config_name" <<'PYTHON'
from pathlib import Path
from runpy import run_path
import json, sys
checks = run_path(sys.argv[1])
site = Path.cwd()
checks['require_previous_sync_paths'](site, sys.argv[3])
for name in json.loads(sys.argv[2]):
    checks['require_sync_repository'](site, site / name)
PYTHON
  if [[ -n "$default_config" ]]; then
    require_current_site
    config_state="$(publish_default_gclient_config)"
    require_current_site
  fi
  if [[ ! -d src/.git ]]; then
    echo "Bootstrapping chromium src (shallow tag ${VERSION})..."
    bootstrap_src_shallow
  else
    update_src_to_pin
  fi

  echo "gclient sync to src@$COMMIT (deps still come from googlesource; proxy helps)..."

  require_current_site
  if [[ -n "$tool_arch" ]]; then
    prepare_linux_deps "$tool_arch"
  fi

  if [[ "$profile" == android ]]; then
    python3 -ISB - "$ROOT_DIR/scripts" "$solution_names" "$config_name" <<'PYTHON'
import json
import os
from pathlib import Path
import stat
import sys

scripts = Path(sys.argv[1])
solutions = json.loads(sys.argv[2])
config_name = sys.argv[3]
sys.path.insert(0, str(scripts))
sys.path.insert(0, str(scripts / 'ci'))
import android_cipd

site = Path.cwd()
for checkout_name in solutions:
    (site / checkout_name / '.git/aegis-android-sync-architecture').unlink(missing_ok=True)
if config_name == '.gclient':
    site_marker = site / '.aegis-android-sync-architecture'
    if android_cipd.site_registration(site) is None:
        site_marker.unlink(missing_ok=True)
    elif os.path.lexists(site_marker):
        entry = site_marker.lstat()
        if os.access(site, os.W_OK) and entry.st_uid == os.geteuid():
            site_marker.unlink()
        elif stat.S_ISREG(entry.st_mode) and entry.st_nlink == 1 and entry.st_uid == os.geteuid():
            fd = os.open(site_marker, os.O_WRONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
            try:
                meta = os.fstat(fd)
                if stat.S_ISREG(meta.st_mode) and meta.st_nlink == 1 and meta.st_uid == os.geteuid():
                    os.ftruncate(fd, 0)
            finally:
                os.close(fd)
PYTHON
  fi
  run_gclient_with_retries 'gclient sync' sync_checkout

  require_current_site
  if [[ "$profile" == android ]]; then
    python3 -ISB - "$ROOT_DIR/scripts" "$tool_arch" "$COMMIT" "$solution_names" "$config_name" <<'PYTHON'
import json
import os
from pathlib import Path
import stat
import sys
import tempfile

scripts = Path(sys.argv[1])
tool_arch = sys.argv[2]
commit = sys.argv[3]
solutions = json.loads(sys.argv[4])
config_name = sys.argv[5]
sys.path.insert(0, str(scripts))
sys.path.insert(0, str(scripts / 'ci'))
import android_cipd

site = Path.cwd()
registration = android_cipd.site_registration(site)
if not (scripts / 'ci/candidate.py').is_file():
    if registration is not None:
        raise RuntimeError('Android sync receipt requires scripts/ci/candidate.py')
    if config_name == '.gclient':
        (site / '.aegis-android-sync-architecture').unlink(missing_ok=True)
    raise SystemExit(0)

from ci.candidate import android_sync_configuration_sha256, parse_gclient_configuration_bytes

def atomic_write(parent_dir, target, text):
    fd, temp_name = tempfile.mkstemp(prefix='.sync-architecture.', dir=parent_dir)
    try:
        os.fchmod(fd, 0o644)
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            fd = None
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, target)
    except BaseException:
        if fd is not None:
            os.close(fd)
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass
        raise

selected_cfg = site / config_name
cfg = parse_gclient_configuration_bytes(selected_cfg.read_bytes(), selected_cfg)
checkout_name = 'src' if 'src' in solutions else (solutions[0] if solutions else 'src')
checkout_path = site / checkout_name
checkout_stat = checkout_path.stat()
config_sha = android_sync_configuration_sha256(checkout_path, tool_arch, configuration=cfg)
record = f'v3 {tool_arch} {commit} {checkout_stat.st_dev}:{checkout_stat.st_ino} {config_sha}\n'
git_dir = checkout_path / '.git'
if git_dir.is_dir() and not git_dir.is_symlink():
    atomic_write(git_dir, git_dir / 'aegis-android-sync-architecture', record)
if config_name == '.gclient':
    site_marker = site / '.aegis-android-sync-architecture'
    if registration is not None:
        try:
            atomic_write(site, site_marker, record)
        except PermissionError:
            fd = os.open(site_marker, os.O_WRONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
            with os.fdopen(fd, 'w', encoding='utf-8') as handle:
                meta = os.fstat(handle.fileno())
                if not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1 or meta.st_uid != os.geteuid():
                    raise ValueError('Registered Android sync architecture marker must be a sync-owned single-link regular file')
                os.ftruncate(handle.fileno(), 0)
                handle.write(record)
                handle.flush()
                os.fsync(handle.fileno())
    else:
        site_marker.unlink(missing_ok=True)
PYTHON
  fi
  if [[ -z "$requested_chromium_root" ]]; then
    printf '%s\n' "$CHROMIUM_ROOT" > "$MARKER"
  fi
  echo "Chromium tree ready at $CHROMIUM_ROOT/src"
  if [[ "$profile" == android ]]; then
    echo "Verify installed Android tools using apps/browser/docs/android.md#verify-cipd-tool-payloads"
    return 0
  fi
  echo "Next:"
  echo "  pnpm --filter @gcsa-aegis/browser apply-patches"
  echo "  pnpm --filter @gcsa-aegis/browser build"
}

# The foreground sync inherits the site lock. The wheel setup runs with FD 8
# closed so its independently managed proxy does not inherit the lock.
run_fetch
