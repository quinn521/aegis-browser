#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
fixture_root="$(mktemp -d "${TMPDIR:-/tmp}/aegis-fetch-toolchain-test.XXXXXX")"
trap 'rm -rf "$fixture_root"' EXIT

fail() {
  printf 'FAIL: %s\n' "$1" >&2
  exit 1
}

assert_file_contains() {
  local file="$1"
  local expected="$2"
  local label="$3"
  if ! grep -Fqx "$expected" "$file"; then
    fail "$label"
  fi
}

export CHROMIUM_ROOT="$fixture_root/chromium"
export AEGIS_WHEELHOUSE="$fixture_root/wheelhouse"
export AEGIS_FIX_VPYTHON_SOURCE_ONLY=1
# shellcheck disable=SC1091
source "$SCRIPT_DIR/fix-vpython-network.sh"

(
  uname() { printf '%s\n' "${TEST_PLATFORM:-Linux}"; }
  flags="$(AEGIS_VPYTHON_WHEEL_ARCH=x86_64 pip_platform_args)"
  [[ -z "$flags" ]] || fail 'Android pip download must use the verified x64 interpreter tags'
  flags="$(AEGIS_VPYTHON_WHEEL_ARCH=aarch64 pip_platform_args)"
  [[ -z "$flags" ]] || fail 'Explicit ARM pip selection must use the verified interpreter tags'
  runner="$fixture_root/emulated-python"
  cat > "$runner" <<'PYTHON'
#!/usr/bin/env python3
import os
from pathlib import Path
import sys

Path(os.environ["TEST_WHEEL_ARGS"]).write_text("\n".join(sys.argv[1:]) + "\n", encoding="utf-8")
PYTHON
  chmod +x "$runner"
  export TEST_WHEEL_ARGS="$fixture_root/wheel-args" AEGIS_VPYTHON_WHEEL_RUNNER="$runner"
  export AEGIS_ANDROID_GCLIENT_RUNNER="$fixture_root/unused-fallback"
  run_wheel_python python3 -m pip --version
  printf '%s\n' python3 -m pip --version > "$fixture_root/expected-wheel-args"
  cmp -s "$fixture_root/wheel-args" "$fixture_root/expected-wheel-args" ||
    fail 'Wheel commands did not run in gclient userspace'

  cache="$fixture_root/x64-vpython-cache"
  cached="$cache/cpython+311/contents/bin/python3"
  mkdir -p "$(dirname "$cached")"
  touch "$cached"
  cat > "$runner" <<'PYTHON'
#!/usr/bin/env python3
import sys

sys.exit(0 if "/cpython+311/" in sys.argv[1] else 1)
PYTHON
  VPYTHON_STORE_ROOTS=("$cache")
  unset AEGIS_VPYTHON_WHEEL_RUNNER
  export AEGIS_ANDROID_GCLIENT_RUNNER="$runner"
  chosen="$(AEGIS_VPYTHON_WHEEL_ARCH=x86_64 find_vpython_cpython)"
  [[ "$chosen" == "$cached" ]] || fail 'x64 wheel helper did not select the cached vpython runtime'
)

(
  export AEGIS_VPYTHON_WHEEL_ARCH=x86_64
  VPYTHON_STORE_ROOTS=("$fixture_root/empty-vpython-store")
  is_selected_vpython() { return 0; }
  run_wheel_python() {
    printf '%s\n' "$*" >> "$fixture_root/system-python-calls"
    return 1
  }
  if find_vpython_cpython; then fail 'Selected a system wheel Python without pip'; fi
  ensure_local_wheel 'crcmod==1.7'
  if grep -Fq ensurepip "$fixture_root/system-python-calls"; then
    fail 'Wheel bootstrap attempted to install pip into a system Python'
  fi
)

project_root="$(cd "$SCRIPT_DIR/../../.." && pwd)"
browser_fetch_command="$(python3 - "$project_root/package.json" <<'PY'
import json
import sys

with open(sys.argv[1], encoding="utf-8") as package_file:
    print(json.load(package_file)["scripts"]["browser:fetch"])
PY
)"
if [[ "$browser_fetch_command" != \
      'pnpm --filter @gcsa-aegis/browser run fetch' ]]; then
  fail 'root browser:fetch must invoke the package script with explicit run'
fi

(
  export AEGIS_RESTART_PYPI_PROXY=1
  printf '12345\n' > "$WHEELHOUSE/.pypi-proxy-$PROXY_PORT.pid"
  curl() { return 0; }
  ps() { printf 'python3 %s/local-pypi-proxy.py --wheelhouse /another-wheelhouse --port %s\n' "$SCRIPT_DIR" "$PROXY_PORT"; }
  kill() { fail 'Proxy restart signaled a different wheelhouse'; }
  if ensure_proxy >/dev/null 2>&1; then
    fail 'Proxy restart accepted a process from a different wheelhouse'
  fi
  if AEGIS_VPYTHON_WHEEL_ARCH=x86_64 AEGIS_RESTART_PYPI_PROXY=0 ensure_proxy >/dev/null 2>&1; then
    fail 'Android proxy reused a listener without its wheelhouse identity'
  fi
  identity="$(python3 -B -c 'import hashlib, os, sys; print(hashlib.sha256(os.fsencode(os.path.realpath(sys.argv[1]))).hexdigest())' "$WHEELHOUSE")"
  AEGIS_VPYTHON_WHEEL_ARCH=x86_64 verify_wheelhouse_proxy "X-Aegis-Wheelhouse: $identity"$'\nX-Aegis-Wheel-Arch: x86_64' ||
    fail 'Android proxy rejected the selected wheelhouse identity'
)

(
  export AEGIS_RESTART_PYPI_PROXY=1 AEGIS_VPYTHON_WHEEL_ARCH=x86_64
  printf '12345\n' > "$WHEELHOUSE/.pypi-proxy-$PROXY_PORT.pid"
  identity="$(python3 -B -c 'import hashlib, os, sys; print(hashlib.sha256(os.fsencode(os.path.realpath(sys.argv[1]))).hexdigest())' "$WHEELHOUSE")"
  stopped="$fixture_root/x64-proxy-stopped"
  started="$fixture_root/x64-proxy-started"
  PYPI_PROXY_LOG="$fixture_root/x64-proxy.log"
  curl() {
    [[ ! -e "$stopped" || -e "$started" ]] || return 1
    printf 'X-Aegis-Wheelhouse: %s\nX-Aegis-Wheel-Arch: x86_64\n' "$identity"
  }
  ps() {
    printf 'python3 %s/local-pypi-proxy.py --wheelhouse %s --port %s --wheel-arch x86_64\n' \
      "$SCRIPT_DIR" "$WHEELHOUSE" "$PROXY_PORT"
  }
  kill() {
    [[ "$*" == '-TERM 12345' ]] || fail 'Restart signaled an unexpected process'
    touch "$stopped"
  }
  nohup() {
    printf '%s\n' "$@" > "$fixture_root/x64-proxy-args"
    touch "$started"
  }
  if ! ensure_proxy > "$fixture_root/x64-restart.log" 2>&1; then
    cat "$fixture_root/x64-restart.log" >&2
    fail 'Could not restart the matching x64 wheel proxy'
  fi
  [[ -e "$stopped" && -e "$started" ]] || fail 'The matching x64 wheel proxy did not restart'
  grep -qx -- '--wheel-arch' "$fixture_root/x64-proxy-args" || fail 'Restart lost the wheel architecture argument'
  grep -qx -- 'x86_64' "$fixture_root/x64-proxy-args" || fail 'Restart changed the wheel architecture'
)

(
  # Exercise real loopback listeners while keeping the fixture offline.
  export AEGIS_USE_PUBLIC_PYPI=0 AEGIS_VPYTHON_WHEEL_ARCH=x86_64
  unset AEGIS_PYPI_PROXY_PORT AEGIS_RESTART_PYPI_PROXY AEGIS_PYPI_PROXY_LOG
  # Local probes must not inherit redirects or connection overrides from a
  # runner's curlrc. Keep the real curl client and the proxy exclusion test.
  curl() { command curl -q "$@"; }
  export http_proxy=http://127.0.0.1:1
  export no_proxy=lower.example NO_PROXY=upper.example
  first="$fixture_root/first-wheel-cache"
  second="$fixture_root/second-wheel-cache"
  retired="$fixture_root/retired-wheel-cache"
  stop_fixture_proxies() {
    local cache pid command
    for cache in "$first" "$second" "$retired"; do
      if [[ -r "$cache/.pypi-proxy-x86_64.endpoint" ]] &&
         read -r pid _ < "$cache/.pypi-proxy-x86_64.endpoint"; then
        command="$(ps -p "$pid" -o command= 2>/dev/null || true)"
        if [[ "$command" == *"local-pypi-proxy.py --wheelhouse $fixture_root/"* ]]; then
          kill -TERM "$pid" 2>/dev/null || true
        fi
      fi
    done
  }
  trap stop_fixture_proxies EXIT

  run_proxy_fixture() (
    export AEGIS_WHEELHOUSE="$1"
    # shellcheck disable=SC1091
    source "$SCRIPT_DIR/fix-vpython-network.sh"
    prepare_wheels() { return 0; }
    local result=0 listener
    main >&2 || result=$?
    if (( result )); then
      listener=${!:-}
      if [[ -n "$listener" ]]; then
        if ! ps -p "$listener" -o pid=,stat=,comm= >&2; then
          wait "$listener" || printf 'Listener exit: %s\n' "$?" >&2
        fi
      fi
      return "$result"
    fi
    [[ "$no_proxy" == "$NO_PROXY" && ",$no_proxy," == *,127.0.0.1,* &&
       ",$no_proxy," == *,lower.example,* && ",$no_proxy," == *,upper.example,* ]] ||
      fail 'The wheel client did not inherit matching loopback exclusions'
    printf '%s\n' "$VPYTHON_AR_URL"
  )

  run_proxy_fixture "$first" > "$fixture_root/first-url" &
  first_setup=$!
  run_proxy_fixture "$first" > "$fixture_root/parallel-url" &
  parallel_setup=$!
  first_status=0
  parallel_status=0
  wait "$first_setup" || first_status=$?
  wait "$parallel_setup" || parallel_status=$?
  if (( first_status || parallel_status )); then
    printf 'Proxy setup exits: %s, %s\n' "$first_status" "$parallel_status" >&2
    for record in "$first/.pypi-proxy-x86_64.endpoint" "$first/.pypi-proxy.log"; do
      if [[ -f "$record" && ! -L "$record" ]]; then
        wc -c "$record" >&2
      else
        printf 'Missing %s\n' "${record##*/}" >&2
      fi
    done
    # The fixture directory disappears on exit. Keep bounded diagnostics from
    # this offline listener only, without dumping the runner environment.
    if [[ -f "$first/.pypi-proxy.log" && ! -L "$first/.pypi-proxy.log" ]]; then
      tail -n 12 "$first/.pypi-proxy.log" | cut -c1-240 | sed 's/^/fixture proxy: /' >&2
    fi
    fail 'Concurrent automatic proxy setup failed'
  fi
  cmp -s "$fixture_root/first-url" "$fixture_root/parallel-url" || fail 'Same wheel cache started two listeners'
  first_url="$(cat "$fixture_root/first-url")"
  [[ -f "$first/.pypi-proxy.log" ]] || fail 'Default proxy log was not created inside the wheel cache'
  second_url="$(AEGIS_PYPI_PROXY_LOG="$second.proxy.log" run_proxy_fixture "$second")"
  [[ -f "$second.proxy.log" && ! -e "$second/.pypi-proxy.log" ]] || fail 'Explicit proxy log was not used'
  [[ "$first_url" != "$second_url" ]] || fail 'Separate wheel caches share a default port'
  [[ "$(AEGIS_PYPI_PROXY_PORT=0 run_proxy_fixture "$first")" == "$first_url" ]] ||
    fail 'Explicit port zero did not reuse the automatic listener'

  wrong_port="${second_url#http://127.0.0.1:}"
  if AEGIS_PYPI_PROXY_PORT="${wrong_port%%/*}" AEGIS_RESTART_PYPI_PROXY=1 \
    run_proxy_fixture "$first" >/dev/null 2>&1; then
    fail 'Explicit port reused a different cache'
  fi
  [[ "$(run_proxy_fixture "$second")" == "$second_url" ]] || fail 'Mismatch interrupted the other cache'

  read -r previous_pid _ < "$first/.pypi-proxy-x86_64.endpoint"
  AEGIS_RESTART_PYPI_PROXY=1 run_proxy_fixture "$first" >/dev/null
  read -r next_pid _ < "$first/.pypi-proxy-x86_64.endpoint"
  [[ "$next_pid" != "$previous_pid" ]] || fail 'Explicit restart did not replace the selected proxy'

  mv -- "$first" "$retired"
  replacement_url="$(run_proxy_fixture "$first")"
  for ((check = 0; check < 50; check++)); do
    state="$(ps -p "$next_pid" -o stat= 2>/dev/null || true)"
    if [[ -z "$state" || "$state" == Z* ]]; then break; fi
    sleep 0.1
  done
  [[ "$check" -lt 50 ]] || fail 'The previous cache listener stayed up after replacement'
  curl --noproxy 127.0.0.1 -fsS --max-time 1 -o /dev/null "$replacement_url" ||
    fail 'The replacement listener did not stay up'
  free_port() {
    python3 -ISB -c 'import socket
with socket.socket() as sock:
    sock.bind(("127.0.0.1", 0))
    print(sock.getsockname()[1])'
  }
  fixed_port="$(free_port)"
  fixed="$fixture_root/fixed-wheel-cache"
  fixed_url="$(AEGIS_PYPI_PROXY_PORT="$fixed_port" run_proxy_fixture "$fixed")"
  pid_file="$fixed/.pypi-proxy-$fixed_port.pid"
  initial_pid="$(cat "$pid_file")"
  [[ "$(AEGIS_PYPI_PROXY_PORT="$fixed_port" run_proxy_fixture "$fixed")" == "$fixed_url" &&
     "$(cat "$pid_file")" == "$initial_pid" ]] || fail 'A stable fixed-port cache lost its listener'
  mv -- "$fixed" "$fixture_root/fixed-wheel-cache-old"
  [[ "$(AEGIS_PYPI_PROXY_PORT="$fixed_port" run_proxy_fixture "$fixed")" == "$fixed_url" ]] ||
    fail 'The replacement cache could not reclaim its explicit port'
  new_pid="$(cat "$pid_file")"
  [[ "$new_pid" != "$initial_pid" ]] || fail 'The replaced cache reused the retired listener'
  AEGIS_PYPI_PROXY_PORT="$fixed_port" AEGIS_RESTART_PYPI_PROXY=1 run_proxy_fixture "$fixed" >/dev/null
  [[ "$(cat "$pid_file")" != "$new_pid" ]] || fail 'The replacement cache could not restart its listener'
  alias_cache="$fixture_root/current-wheel-cache"
  mkdir "$fixture_root/cache-a" "$fixture_root/cache-b"
  ln -s "$fixture_root/cache-a" "$alias_cache"
  alias_port="$(free_port)"
  alias_url="$(AEGIS_PYPI_PROXY_PORT="$alias_port" run_proxy_fixture "$alias_cache")"
  alias_pid_file=".pypi-proxy-$alias_port.pid"
  alias_pid="$(cat "$fixture_root/cache-a/$alias_pid_file")"
  ln -s "$fixture_root/cache-b" "$fixture_root/next-cache"
  python3 -ISB -c 'import os, sys; os.replace(sys.argv[1], sys.argv[2])' "$fixture_root/next-cache" "$alias_cache"
  [[ "$(AEGIS_PYPI_PROXY_PORT="$alias_port" run_proxy_fixture "$alias_cache")" == "$alias_url" ]] ||
    fail 'Retargeting a cache alias did not release its explicit port'
  [[ "$(cat "$fixture_root/cache-b/$alias_pid_file")" != "$alias_pid" ]] ||
    fail 'The new cache target reused the old listener'

)

(
  unset AEGIS_VPYTHON_WHEEL_ARCH
  export AEGIS_USE_PUBLIC_PYPI=0 AEGIS_RESTART_PYPI_PROXY=1
  prepare_wheels() { return 0; }
  ensure_proxy() { return 42; }
  if main >/dev/null 2>&1; then
    fail 'An explicit proxy restart returned success after the proxy refused it'
  fi
  AEGIS_RESTART_PYPI_PROXY=0 main >/dev/null 2>&1 ||
    fail 'The optional native proxy startup no longer permits fallback'
)

(
  unset AEGIS_VPYTHON_WHEEL_ARCH
  proxy_started="$fixture_root/proxy-started"
  export PYPI_PROXY_LOG="$fixture_root/native-proxy.log"
  curl() { [[ -f "$proxy_started" ]]; }
  nohup() {
    printf '%s\n' "$@" > "$fixture_root/native-proxy-args"
    touch "$proxy_started"
  }
  ensure_proxy >/dev/null
  [[ -f "$proxy_started" ]] || fail 'The native wheel proxy did not start'
  if grep -qx -- '--wheel-arch' "$fixture_root/native-proxy-args"; then
    fail 'The default proxy was given a forced wheel architecture'
  fi
)

(
  export AEGIS_VPYTHON_WHEEL_ARCH=x86_64
  uname() { printf 'Linux\n'; }
  find_vpython_cpython() { printf '%s\n' python3.11; }
  compatible_wheel_index() {
    printf '.' >> "$fixture_root/index-count"
    printf 'packaging==24.1\t%s\n' "$WHEELHOUSE/packaging-24.1-py3-none-any.whl"
  }
  run_wheel_python() {
    printf '%s\n' "$*" >> "$fixture_root/prefetch-arguments"
  }
  touch "$WHEELHOUSE/numpy-1.23.5-cp311-cp311-manylinux2014_aarch64.whl"
  printf '%s\n' 'numpy==1.23.5' 'packaging==24.1' > "$fixture_root/prefetch-requirements"
  prefetch_requirements_wheels "$fixture_root/prefetch-requirements" >/dev/null
  assert_file_contains "$fixture_root/prefetch-arguments" \
    "python3.11 -m pip download --only-binary=:all: --no-deps numpy==1.23.5 -d $WHEELHOUSE" \
    'Missing x64 wheel did not use the target interpreter native tags'
  if grep -q 'packaging==24.1' "$fixture_root/prefetch-arguments"; then
    fail 'A compatible cached wheel was downloaded again'
  fi
  [[ "$(cat "$fixture_root/index-count")" == . ]] || fail 'Wheel prefetch rescanned existing wheels after a download'
)

python3 -B - "$SCRIPT_DIR/local-pypi-proxy.py" "$fixture_root/cross-architecture" <<'PYTHON'
from pathlib import Path
from runpy import run_path
import sys

handler = object.__new__(run_path(sys.argv[1])["Handler"])
handler.wheelhouse = Path(sys.argv[2])
handler.wheelhouse.mkdir()
native = "tool-1.0-cp311-cp311-manylinux2014_aarch64.whl"
qemu = "tool-1.0-cp311-cp311-manylinux2014_x86_64.whl"
shared = "tool-2.0-py3-none-any.whl"
(handler.wheelhouse / native).touch()
handler.wheel_arch = "x86_64"
assert not handler._local_wheels("tool"), "ARM-only cache would hide upstream x64 wheels"
for wheel in (qemu, shared):
    (handler.wheelhouse / wheel).touch()
assert {wheel.name for wheel in handler._local_wheels("tool")} == {qemu, shared}
handler.wheel_arch = "aarch64"
assert {wheel.name for wheel in handler._local_wheels("tool")} == {native, shared}
PYTHON

store_root="$fixture_root/vpython-store"
wheels_req="$store_root/wheels+fixture/contents/requirements.txt"
vpython_req="$store_root/vpython_requirements+fixture/contents/requirements.txt"
hyphen_req="$store_root/vpython_requirements-fixture/contents/requirements.txt"
mkdir -p "$(dirname "$wheels_req")" "$(dirname "$vpython_req")" "$(dirname "$hyphen_req")"
printf 'pyyaml==5.4.1+chromium.1\n' > "$wheels_req"
printf '%s\n' \
  'crcmod==1.7+chromium.4' \
  'aioquic==1.2.0+chromium.1' \
  'aioquic==1.2.0+chromium.2' \
  'cffi==1.15.1+chromium.2' \
  'psutil==5.8.0+chromium.3' \
  'unverified-package==2.0+chromium.9' \
  > "$vpython_req"
printf 'crcmod==1.7+chromium.4\n' > "$hyphen_req"
# shellcheck disable=SC2034  # Consumed by the sourced scan_cached_requirements.
VPYTHON_STORE_ROOTS=("$store_root")

scan_cached_requirements >/dev/null
assert_file_contains "$wheels_req" 'pyyaml==6.0.2' \
  'wheels+ requirements cache was not patched'
assert_file_contains "$vpython_req" 'crcmod==1.7' \
  'vpython_requirements+ cache was not patched'
assert_file_contains "$hyphen_req" 'crcmod==1.7' \
  'hyphenated vpython_requirements- cache was not patched'
assert_file_contains "$vpython_req" 'aioquic==1.2.0' \
  'verified aioquic Chromium pin was not mapped to its public wheel'
assert_file_contains "$vpython_req" 'cffi==1.15.1' \
  'cffi Chromium pin was not mapped to its public wheel'
assert_file_contains "$vpython_req" 'psutil==6.1.1' \
  'psutil Chromium pin was not mapped to a buildable public wheel'
assert_file_contains "$vpython_req" 'aioquic==1.2.0+chromium.2' \
  'unverified aioquic Chromium revision must remain unchanged'
assert_file_contains "$vpython_req" 'unverified-package==2.0+chromium.9' \
  'unverified Chromium local-version pin must remain unchanged'

if python3 - "$SCRIPT_DIR/fetch-chromium.sh" "$SCRIPT_DIR/status.sh" <<'PY'
from pathlib import Path
import re
import sys

unsafe = re.compile(r"\$[A-Za-z_][A-Za-z0-9_]*[^\x00-\x7f]")
matches = []
for name in sys.argv[1:]:
    for line_number, line in enumerate(Path(name).read_text().splitlines(), 1):
        if unsafe.search(line):
            matches.append(f"{name}:{line_number}:{line}")
if matches:
    print("\n".join(matches))
    raise SystemExit(1)
PY
then
  :
else
  fail 'shell variables next to Chinese punctuation must use braces'
fi

if [[ -n "${AEGIS_PYTHON_COVERAGE_BIN:-}" ]]; then
  PYTHONDONTWRITEBYTECODE=1 \
    "$AEGIS_PYTHON_COVERAGE_BIN" run \
    --source="${AEGIS_PYTHON_COVERAGE_SOURCE:?}" --parallel-mode \
    "$SCRIPT_DIR/local-pypi-proxy_test.py"
else
  PYTHONDONTWRITEBYTECODE=1 python3 "$SCRIPT_DIR/local-pypi-proxy_test.py"
fi
printf 'PASS: Chromium fetch toolchain fixtures\n'
