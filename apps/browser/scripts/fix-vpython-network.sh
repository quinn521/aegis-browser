#!/usr/bin/env bash
# Work around Google Artifact Registry (us-python.pkg.dev) being unreachable:
# 1) Build local wheels for Chromium-only / sdist-only pins (e.g. crcmod)
# 2) Serve a merge proxy (local wheels + pypi.org) because vpython uses pip --isolated
# 3) Rewrite +chromium.N pins in cached requirements.txt files
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [[ -z "${CHROMIUM_ROOT:-}" ]]; then
  # shellcheck disable=SC1091
  source "$SCRIPT_DIR/common.sh"
fi
WHEELHOUSE="${AEGIS_WHEELHOUSE:-$CHROMIUM_ROOT/.aegis-wheels}"
PYPI_PROXY_LOG="${AEGIS_PYPI_PROXY_LOG:-$WHEELHOUSE/.pypi-proxy.log}"
PROXY_PORT="${AEGIS_PYPI_PROXY_PORT:-4173}"
PROXY_ENDPOINT=""
if [[ -n "${AEGIS_VPYTHON_WHEEL_ARCH:-}" && "${AEGIS_PYPI_PROXY_PORT:-0}" == 0 ]]; then
  PROXY_PORT=0
  PROXY_ENDPOINT="$WHEELHOUSE/.pypi-proxy-$AEGIS_VPYTHON_WHEEL_ARCH.endpoint"
fi
PROXY_URL="http://127.0.0.1:${PROXY_PORT}/simple/"
mkdir -p "$WHEELHOUSE/simple"

vpython_uid="$(id -u)"
VPYTHON_STORE_ROOTS=(
  "${HOME}/.cache/vpython-root.${vpython_uid}/store"
  "${HOME}/Library/Caches/vpython-root.${vpython_uid}/store"
)

run_wheel_python() {
  local runner="${AEGIS_VPYTHON_WHEEL_RUNNER:-}"
  if [[ -z "$runner" && -n "${AEGIS_ANDROID_GCLIENT_RUNNER:-}" && "$(uname -s)" == Linux ]]; then
    runner="$AEGIS_ANDROID_GCLIENT_RUNNER"
  fi
  if [[ -n "$runner" ]]; then
    "$runner" "$@"
  else
    "$@"
  fi
}

is_selected_vpython() {
  run_wheel_python "$1" -B -c 'import platform, struct, sys
machine = platform.machine().lower()
machine = {"amd64": "x86_64", "arm64": "aarch64"}.get(machine, machine)
sys.exit(not (sys.implementation.name == "cpython" and sys.version_info[:2] == (3, 11)
              and struct.calcsize("P") == 8 and machine == sys.argv[1]))
' "$AEGIS_VPYTHON_WHEEL_ARCH" >/dev/null 2>&1
}

find_vpython_cpython() {
  local root py
  if [[ -n "${AEGIS_VPYTHON_WHEEL_ARCH:-}" ]]; then
    for root in "${VPYTHON_STORE_ROOTS[@]}"; do
      [[ -d "$root" ]] || continue
      while IFS= read -r -d '' py; do
        if is_selected_vpython "$py"; then
          printf '%s\n' "$py"
          return
        fi
      done < <(find "$root" \( -path '*/cpython+*/contents/bin/python3' -o -path '*/cpython-*/contents/bin/python3' \) -print0 2>/dev/null)
    done
    for py in python3.11 python3; do
      if is_selected_vpython "$py" && run_wheel_python "$py" -m pip --version >/dev/null 2>&1; then
        printf '%s\n' "$py"
        return
      fi
    done
    return 1
  fi
  for root in "${VPYTHON_STORE_ROOTS[@]}"; do
    [[ -d "$root" ]] || continue
    # CIPD store dirs historically used '+' (cpython+…); newer layouts use '-'.
    py="$(find "$root" \( -path '*/cpython+*/contents/bin/python3' -o -path '*/cpython-*/contents/bin/python3' \) 2>/dev/null | head -n 1 || true)"
    if [[ -n "$py" ]]; then
      echo "$py"
      return 0
    fi
  done
  return 1
}

pip_platform_args() {
  # A selected CPython supplies its own platform tags, including under QEMU.
  if [[ -n "${AEGIS_VPYTHON_WHEEL_ARCH:-}" ]]; then return 0; fi
  if [[ "$(uname -s)" == Linux ]]; then
    local architecture="${AEGIS_VPYTHON_WHEEL_ARCH:-$(uname -m)}"
    case "$architecture" in
      aarch64|arm64) architecture=aarch64 ;;
      x86_64|x64|amd64) architecture=x86_64 ;;
      *) return 1 ;;
    esac
    echo --python-version 311 --abi cp311 --abi abi3 \
      --platform "manylinux_2_17_$architecture" --platform "manylinux2014_$architecture" \
      --platform "linux_$architecture" --platform any
  else
    echo --python-version 311 --abi cp311 \
      --platform macosx_11_0_arm64 --platform macosx_10_9_universal2 --platform any
  fi
}

# Prefer merge proxy so --isolated pip can see local crcmod wheels AND pypi.org.
# Set AEGIS_USE_PUBLIC_PYPI=1 to force plain PyPI (will break crcmod).
if [[ "${AEGIS_USE_PUBLIC_PYPI:-0}" == "1" ]]; then
  export VPYTHON_AR_URL="${VPYTHON_AR_URL:-https://pypi.org/simple/}"
else
  export VPYTHON_AR_URL="$PROXY_URL"
fi

patch_requirements() {
  local req="$1"
  [[ -f "$req" ]] || return 0
  local dirty=0
  if grep -qE '^pyyaml==5\.4\.1([+]chromium\.1)?$' "$req"; then
    sed -i.bak -E 's/^pyyaml==5\.4\.1([+]chromium\.1)?$/pyyaml==6.0.2/' "$req"
    dirty=1
  fi
  if grep -q '^crcmod==1\.7+chromium\.4$' "$req"; then
    sed -i.bak 's/^crcmod==1\.7+chromium\.4$/crcmod==1.7/' "$req"
    dirty=1
  fi
  # Chromium 151's exact aioquic pin has a validated public-wheel fallback.
  # Keep mappings exact: other +chromium builds may contain downstream changes.
  if grep -q '^aioquic==1\.2\.0+chromium\.1$' "$req"; then
    sed -i.bak 's/^aioquic==1\.2\.0+chromium\.1$/aioquic==1.2.0/' "$req"
    dirty=1
  fi
  # Chromium 155 Android host: more +chromium local versions with public twins.
  if grep -q '^cffi==1\.15\.1+chromium\.2$' "$req"; then
    sed -i.bak 's/^cffi==1\.15\.1+chromium\.2$/cffi==1.15.1/' "$req"
    dirty=1
  fi
  if grep -q '^google-crc32c==1\.5\.0+chromium\.1$' "$req"; then
    sed -i.bak 's/^google-crc32c==1\.5\.0+chromium\.1$/google-crc32c==1.5.0/' "$req"
    dirty=1
  fi
  if grep -q '^numpy==1\.23\.5+chromium\.4$' "$req"; then
    sed -i.bak 's/^numpy==1\.23\.5+chromium\.4$/numpy==1.23.5/' "$req"
    dirty=1
  fi
  if grep -q '^pandas==1\.5\.3+chromium\.1$' "$req"; then
    sed -i.bak 's/^pandas==1\.5\.3+chromium\.1$/pandas==1.5.3/' "$req"
    dirty=1
  fi
  if grep -q '^pexpect==4\.8\.0+chromium\.1$' "$req"; then
    sed -i.bak 's/^pexpect==4\.8\.0+chromium\.1$/pexpect==4.8.0/' "$req"
    dirty=1
  fi
  # Yanked / unavailable on public PyPI — bump to nearest public wheel.
  if grep -q '^grpc-google-iam-v1==0\.12\.3$' "$req"; then
    sed -i.bak 's/^grpc-google-iam-v1==0\.12\.3$/grpc-google-iam-v1==0.12.4/' "$req"
    dirty=1
  fi
  # markupsafe 2.0.1 has no cp311 wheel left on PyPI.
  if grep -q '^markupsafe==2\.0\.1$' "$req"; then
    sed -i.bak 's/^markupsafe==2\.0\.1$/markupsafe==2.1.5/' "$req"
    dirty=1
  fi
  # lxml 4.9.3 没有 aarch64 的 manylinux wheel。
  if grep -q '^lxml==4\.9\.3$' "$req"; then
    sed -i.bak 's/^lxml==4\.9\.3$/lxml==4.9.4/' "$req"
    dirty=1
  fi
  # mozinfo 1.2.2 已从 PyPI 下架。
  if grep -q '^mozinfo==1\.2\.2$' "$req"; then
    sed -i.bak 's/^mozinfo==1\.2\.2$/mozinfo==1.2.3/' "$req"
    dirty=1
  fi
  # oauth2client 3.x 已无 binary。
  if grep -q '^oauth2client==3\.0\.0$' "$req"; then
    sed -i.bak 's/^oauth2client==3\.0\.0$/oauth2client==4.1.3/' "$req"
    dirty=1
  fi
  # psutil 5.8/5.9（含 +chromium）没有可用的 cp311 aarch64 预编译 wheel，改用可源码构建的公开版本。
  if grep -qE '^psutil==5\.(8\.0|9\.8)([+]chromium\.[0-9]+)?$' "$req"; then
    sed -i.bak -E 's/^psutil==5\.(8\.0|9\.8)([+]chromium\.[0-9]+)?$/psutil==6.1.1/' "$req"
    dirty=1
  fi
  # pycparser 2.19 已无 binary。
  if grep -q '^pycparser==2\.19$' "$req"; then
    sed -i.bak 's/^pycparser==2\.19$/pycparser==2.22/' "$req"
    dirty=1
  fi
  # pylsqpack 0.3.12 已无 binary。
  if grep -q '^pylsqpack==0\.3\.12$' "$req"; then
    sed -i.bak 's/^pylsqpack==0\.3\.12$/pylsqpack==0.3.18/' "$req"
    dirty=1
  fi
  if [[ "$dirty" -eq 1 ]]; then
    echo "Patched Chromium-only / yanked pins in $req"
  fi
}

compatible_wheel_index() {
  run_wheel_python "$1" -B -c '
from pathlib import Path
import sys
from runpy import run_path
from pip._vendor.packaging.tags import sys_tags
from pip._vendor.packaging.utils import parse_wheel_filename

tags = set(sys_tags())
compatible = run_path(sys.argv[2])["compatible_crcmod_payload"]
for candidate in sorted(Path(sys.argv[1]).glob("*.whl")):
    try:
        name, version, _, wheel_tags = parse_wheel_filename(candidate.name)
    except ValueError:
        continue
    if tags.intersection(wheel_tags) and compatible(candidate, sys.argv[3]):
        print(f"{name}=={version}\t{candidate}")
' "${2:-$WHEELHOUSE}" "$SCRIPT_DIR/local-pypi-proxy.py" "$AEGIS_VPYTHON_WHEEL_ARCH"
}

find_compatible_local_wheel() {
  local spec="$1" index="$2" name version
  name="$(printf '%s' "${spec%%==*}" | tr '[:upper:]' '[:lower:]' | sed -E 's/[._-]+/-/g')"
  version="${spec#*==}"
  awk -F '\t' -v pin="$name==$version" '$1 == pin { print $2; exit }' <<< "$index"
}

build_local_wheel() (
  local py="$1" spec="$2" staging index wheel
  staging="$(mktemp -d "$WHEELHOUSE/.build-wheel.XXXXXXXX")" || return 1
  trap 'rm -rf -- "$staging"' EXIT
  if [[ -n "${AEGIS_VPYTHON_WHEEL_ARCH:-}" && -z "${CC:-}" ]] &&
     command -v "${AEGIS_VPYTHON_WHEEL_ARCH}-linux-gnu-gcc" >/dev/null; then
    export CC="${AEGIS_VPYTHON_WHEEL_ARCH}-linux-gnu-gcc"
  fi
  run_wheel_python "$py" -m pip wheel --no-cache-dir --no-deps "$spec" -w "$staging" || return 1
  if [[ -n "${AEGIS_VPYTHON_WHEEL_ARCH:-}" ]]; then
    index="$(compatible_wheel_index "$py" "$staging")" || return 1
    wheel="$(find_compatible_local_wheel "$spec" "$index")"
    if [[ ! -f "$wheel" ]]; then
      echo "Built wheel for $spec does not match $AEGIS_VPYTHON_WHEEL_ARCH; check the target compiler." >&2
      return 1
    fi
    mv -f -- "$wheel" "$WHEELHOUSE/"
  else
    mv -f -- "$staging"/*.whl "$WHEELHOUSE/"
  fi
)

ensure_local_wheel() {
  local spec="$1"
  local name="${spec%%=*}"
  local existing="" py311="" index=""
  if [[ -n "${AEGIS_VPYTHON_WHEEL_ARCH:-}" ]]; then
    if ! py311="$(find_vpython_cpython)"; then
      echo "Waiting for ${AEGIS_VPYTHON_WHEEL_ARCH} CPython 3.11 before preparing $spec"
      return 0
    fi
    index="$(compatible_wheel_index "$py311" 2>/dev/null || true)"
    existing="$(find_compatible_local_wheel "$spec" "$index")"
  else
    existing="$(find "$WHEELHOUSE" -maxdepth 1 -iname "${name}-*.whl" 2>/dev/null | head -n 1 || true)"
  fi
  if [[ -z "$existing" ]]; then
    if [[ -z "$py311" ]]; then py311="$(find_vpython_cpython || true)"; fi
    # Before the first vpython bootstrap, fall back to system python3 only when
    # it already has pip (Debian slim images often ship python3 without pip).
    if [[ -z "$py311" ]]; then
      local sys_py
      sys_py="$(command -v python3 || true)"
      if [[ -n "$sys_py" ]] && "$sys_py" -m pip --version >/dev/null 2>&1; then
        py311="$sys_py"
        echo "Using system python3 for wheel bootstrap: $py311"
      fi
    fi
    if [[ -z "$py311" ]]; then
      echo "No vpython cpython yet — cannot build/download $spec wheel"
      return 0
    fi
    echo "Downloading/building wheel $spec -> $WHEELHOUSE"
    if ! run_wheel_python "$py311" -m pip --version >/dev/null 2>&1; then
      local store managed=false
      for store in "${VPYTHON_STORE_ROOTS[@]}"; do
        [[ "$py311" == "$store"/* ]] && managed=true
      done
      if [[ "$managed" != true ]]; then
        echo "Skipping wheel bootstrap: $py311 has no pip." >&2
        return 0
      fi
      run_wheel_python "$py311" -m ensurepip --upgrade >/dev/null 2>&1 || return 1
    fi
    # shellcheck disable=SC2046
    run_wheel_python "$py311" -m pip download --only-binary=:all: $(pip_platform_args) \
      "$spec" -d "$WHEELHOUSE" 2>/dev/null \
      || run_wheel_python "$py311" -m pip download --only-binary=:all: "$spec" -d "$WHEELHOUSE" 2>/dev/null \
      || build_local_wheel "$py311" "$spec" \
      || echo "WARNING: wheel build failed for $spec"
    if [[ -n "${AEGIS_VPYTHON_WHEEL_ARCH:-}" ]]; then
      index="$(compatible_wheel_index "$py311" 2>/dev/null || true)"
      existing="$(find_compatible_local_wheel "$spec" "$index")"
    else
      existing="$(find "$WHEELHOUSE" -maxdepth 1 -iname "${name}-*.whl" 2>/dev/null | head -n 1 || true)"
    fi
  fi
  if [[ -n "$existing" ]]; then
    local pkg
    pkg="$(echo "$name" | tr '[:upper:]' '[:lower:]' | tr '_' '-')"
    mkdir -p "$WHEELHOUSE/simple/$pkg"
    cp -f "$existing" "$WHEELHOUSE/simple/$pkg/"
    local whl
    whl="$(basename "$existing")"
    cat > "$WHEELHOUSE/simple/$pkg/index.html" <<EOF
<!DOCTYPE html><html><body>
<a href="${whl}">${whl}</a>
</body></html>
EOF
    echo "Indexed local wheel $pkg -> $whl"
  else
    echo "WARNING: no wheel for $spec"
  fi
}

prefetch_requirements_wheels() {
  local req="$1"
  [[ -f "$req" ]] || return 0
  local py311
  py311="$(find_vpython_cpython || true)"
  [[ -n "$py311" ]] || return 0
  echo "Prefetching wheels from $req"
  # crcmod 1.7 没有公网 binary；整文件 -r 还会因某个下架 pin 全盘失败。
  # 逐条 --no-deps，已有 wheel 则跳过。
  local tmp name ver name_us pin index=""
  if [[ -n "${AEGIS_VPYTHON_WHEEL_ARCH:-}" ]]; then
    index="$(compatible_wheel_index "$py311" 2>/dev/null || true)"
  fi
  tmp="$(mktemp)"
  grep -vE '^(crcmod)==' "$req" > "$tmp" || true
  while IFS= read -r spec || [[ -n "$spec" ]]; do
    [[ -z "$spec" || "$spec" == \#* || "$spec" == crcmod==* ]] && continue
    # Skip markers that cannot match this Linux host before paying pip startup cost.
    if [[ "$(uname -s)" == "Linux" ]]; then
      if grep -Eq "sys_platform[[:space:]]*==[[:space:]]*['\"]darwin['\"]|sys_platform[[:space:]]*==[[:space:]]*['\"]win32['\"]" <<<"$spec"; then
        continue
      fi
      if [[ "${AEGIS_VPYTHON_WHEEL_ARCH:-$(uname -m)}" == aarch64 ]] && \
         grep -Eq "platform_machine[[:space:]]*==[[:space:]]*['\"]x86_64['\"]" <<<"$spec"; then
        continue
      fi
    fi
    name="${spec%%=*}"
    # Strip environment markers from the version token used for wheel lookup.
    ver="${spec##*=}"
    ver="${ver%% *}"
    name_us="${name//-/_}"
    if [[ -n "${AEGIS_VPYTHON_WHEEL_ARCH:-}" ]]; then
      pin="${spec%%;*}"
      pin="${pin%%[[:space:]]*}"
      if [[ "$pin" == *==* && -n "$(find_compatible_local_wheel "$pin" "$index")" ]]; then
        continue
      fi
    elif find "$WHEELHOUSE" \( -iname "${name}-${ver}-*.whl" -o -iname "${name_us}-${ver}-*.whl" \) 2>/dev/null | grep -q .; then
      continue
    fi
    echo "Prefetch $spec"
    # shellcheck disable=SC2046
    # pip reuses downloads already in its destination. Keep the initial cache
    # snapshot for this scan rather than starting x64 Python for every new wheel.
    (
      unset VPYTHON_AR_URL
      export PIP_INDEX_URL="https://pypi.org/simple" PIP_DISABLE_PIP_VERSION_CHECK=1
      run_wheel_python "$py311" -m pip download --only-binary=:all: --no-deps $(pip_platform_args) \
        "$spec" -d "$WHEELHOUSE"
    ) || true
  done < "$tmp"
  rm -f "$tmp"
  # Index ALL wheels per package (do not overwrite with the last file).
  python3 - "$WHEELHOUSE" <<'PY'
from pathlib import Path
import sys
wh = Path(sys.argv[1])
simple = wh / "simple"
simple.mkdir(parents=True, exist_ok=True)
pkgs: dict[str, list[Path]] = {}
for whl in list(wh.glob("*.whl")) + list(simple.glob("*/*.whl")):
    if not whl.is_file():
        continue
    pkg = whl.name.split("-", 1)[0].lower().replace("_", "-")
    pkgs.setdefault(pkg, []).append(whl)
for pkg, wheels in pkgs.items():
    d = simple / pkg
    d.mkdir(parents=True, exist_ok=True)
    names = []
    seen = set()
    for w in wheels:
        dest = d / w.name
        if w.resolve() != dest.resolve():
            dest.write_bytes(w.read_bytes())
        if w.name not in seen:
            seen.add(w.name)
            names.append(w.name)
    body = "\n".join(f'<a href="{n}">{n}</a><br/>' for n in sorted(names))
    (d / "index.html").write_text(f"<!DOCTYPE html><html><body>\n{body}\n</body></html>\n")
print(f"Indexed {len(pkgs)} local packages")
PY
}

refresh_simple_root_index() {
  {
    echo '<!DOCTYPE html><html><body>'
    for d in "$WHEELHOUSE"/simple/*/; do
      [[ -d "$d" ]] || continue
      pkg="$(basename "$d")"
      [[ "$pkg" == "simple" ]] && continue
      echo "<a href=\"${pkg}/\">${pkg}</a>"
    done
    echo '</body></html>'
  } > "$WHEELHOUSE/simple/index.html"
}

verify_wheelhouse_proxy() {
  local headers="$1" expected actual actual_arch
  [[ -n "${AEGIS_VPYTHON_WHEEL_ARCH:-}" ]] || return 0
  expected="$(python3 -B -c 'import hashlib, os, sys; from pathlib import Path
print(hashlib.sha256(os.fsencode(Path(sys.argv[1]).resolve())).hexdigest())
' "$WHEELHOUSE")"
  actual="$(awk 'tolower($1) == "x-aegis-wheelhouse:" { gsub(/\r/, "", $2); print $2 }' <<< "$headers")"
  actual_arch="$(awk 'tolower($1) == "x-aegis-wheel-arch:" { gsub(/\r/, "", $2); print $2 }' <<< "$headers")"
  if [[ "$actual" != "$expected" || "$actual_arch" != "$AEGIS_VPYTHON_WHEEL_ARCH" ]]; then
    echo "Proxy $PROXY_URL serves a different wheelhouse or architecture. Configure a free PyPI proxy port." >&2
    return 1
  fi
}

read_proxy_record() {
  python3 -ISB -c 'from runpy import run_path
import sys
read_endpoint = run_path(sys.argv[1])["read_endpoint"]
try:
    print(read_endpoint(sys.argv[2], sys.argv[3] == "port"))
except (OSError, ValueError):
    sys.exit(1)' "$SCRIPT_DIR/local-pypi-proxy.py" "$1" "$2"
}

load_proxy_endpoint() {
  local record port
  record="$(read_proxy_record "$PROXY_ENDPOINT" port)" || return 1
  read -r pid port <<< "$record"
  PROXY_PORT="$port"
  PROXY_URL="http://127.0.0.1:$port/simple/"
}

ensure_proxy() {
  if [[ -z "$PROXY_ENDPOINT" ]] &&
     [[ ! "$PROXY_PORT" =~ ^[1-9][0-9]{0,4}$ || "$PROXY_PORT" -gt 65535 ]]; then
    echo "Invalid PyPI proxy port: $PROXY_PORT" >&2
    return 1
  fi
  refresh_simple_root_index
  local bypass="${no_proxy:-}" address
  if [[ "$bypass" == '*' || "${NO_PROXY:-}" == '*' ]]; then
    bypass='*'
  else
    if [[ -n "${NO_PROXY:-}" && "$NO_PROXY" != "$bypass" ]]; then
      bypass="${bypass:+$bypass,}$NO_PROXY"
    fi
    for address in localhost 127.0.0.1 ::1; do
      case ",$bypass," in
        *",$address,"*) ;;
        *) bypass="${bypass:+$bypass,}$address" ;;
      esac
    done
  fi
  export NO_PROXY="$bypass" no_proxy="$bypass"

  local pid="" previous_pid="" command headers expected_arguments
  local bind_port="$PROXY_PORT"
  if [[ -n "$PROXY_ENDPOINT" ]]; then
    bind_port=0
    load_proxy_endpoint || true
    if [[ "${AEGIS_RESTART_PYPI_PROXY:-0}" == 1 ]]; then previous_pid="$pid"; fi
  fi
  local -a proxy_arguments=(--wheelhouse "$WHEELHOUSE" --port "$bind_port")
  if [[ -n "${AEGIS_VPYTHON_WHEEL_ARCH:-}" ]]; then
    proxy_arguments+=(--wheel-arch "$AEGIS_VPYTHON_WHEEL_ARCH")
  fi
  if [[ "$PROXY_PORT" != 0 ]] &&
     headers="$(curl -fsS --noproxy 127.0.0.1 --max-time 1 -D - -o /dev/null "$PROXY_URL" 2>/dev/null)"; then
    if verify_wheelhouse_proxy "$headers"; then
      if [[ "${AEGIS_RESTART_PYPI_PROXY:-0}" != 1 ]]; then
        echo "aegis-pypi-proxy already up at $PROXY_URL"
        return 0
      fi
      if [[ -z "$PROXY_ENDPOINT" ]]; then
        pid="$(read_proxy_record "$WHEELHOUSE/.pypi-proxy-$PROXY_PORT.pid" pid)" || return 1
      fi
      if [[ ! "$pid" =~ ^[1-9][0-9]*$ ]]; then
        echo "Cannot restart $PROXY_URL without this wheelhouse's proxy PID." >&2
        return 1
      fi
      command="$(ps -p "$pid" -o command= 2>/dev/null || true)"
      printf -v expected_arguments ' %s' "${proxy_arguments[@]}"
      if [[ "$command" != *"/local-pypi-proxy.py$expected_arguments" ]]; then
        echo "Proxy PID $pid does not match $PROXY_URL and $WHEELHOUSE." >&2
        return 1
      fi
      kill -TERM "$pid" || return 1
      local attempt
      for ((attempt = 0; attempt < 30; attempt++)); do
        if ! curl -fsS --noproxy 127.0.0.1 --max-time 1 "$PROXY_URL" >/dev/null 2>&1; then break; fi
        sleep 0.2
      done
      if [[ "$attempt" == 30 ]]; then
        echo "Proxy $PROXY_URL did not stop." >&2
        return 1
      fi
    elif [[ -z "$PROXY_ENDPOINT" ]]; then
      return 1
    fi
  fi

  echo "Starting aegis-pypi-proxy for $WHEELHOUSE (port $bind_port)"
  nohup env http_proxy="${http_proxy:-}" https_proxy="${https_proxy:-}" \
    HTTP_PROXY="${HTTP_PROXY:-}" HTTPS_PROXY="${HTTPS_PROXY:-}" \
    NO_PROXY="$NO_PROXY" no_proxy="$no_proxy" \
    python3 "$SCRIPT_DIR/local-pypi-proxy.py" "${proxy_arguments[@]}" \
    9<&- >>"$PYPI_PROXY_LOG" 2>&1 &
  local i=0
  while (( i < 30 )); do
    if { [[ -z "$PROXY_ENDPOINT" ]] || { load_proxy_endpoint && [[ "$pid" != "$previous_pid" ]]; }; } &&
       headers="$(curl -fsS --noproxy 127.0.0.1 --max-time 1 -D - -o /dev/null "$PROXY_URL" 2>/dev/null)" &&
       verify_wheelhouse_proxy "$headers"; then
      echo "aegis-pypi-proxy ready at $PROXY_URL"
      return 0
    fi
    sleep 0.2
    i=$((i + 1))
  done
  echo "WARNING: aegis-pypi-proxy failed to start — see $PYPI_PROXY_LOG"
  return 1
}

scan_cached_requirements() {
  local root req
  local found=0
  shopt -s nullglob
  for root in "${VPYTHON_STORE_ROOTS[@]}"; do
    for req in \
      "$root"/wheels+*/contents/requirements.txt \
      "$root"/wheels-*/contents/requirements.txt \
      "$root"/vpython_requirements+*/contents/requirements.txt \
      "$root"/vpython_requirements-*/contents/requirements.txt; do
      found=1
      patch_requirements "$req"
      prefetch_requirements_wheels "$req"
    done
    # Newer UV layouts may nest requirements outside the historical CIPD names.
    while IFS= read -r req; do
      [[ -n "$req" ]] || continue
      found=1
      patch_requirements "$req"
      prefetch_requirements_wheels "$req"
    done < <(find "$root" -type f -name requirements.txt 2>/dev/null | head -n 40)
  done
  if [[ "$found" -eq 0 ]]; then
    echo "No cached wheels requirements yet — will patch after first vpython attempt if needed."
  fi
}

prepare_wheels() {
  scan_cached_requirements
  ensure_local_wheel 'crcmod==1.7'
}

main() {
  # Keep loopback off Clash / system proxy.
  export NO_PROXY="${NO_PROXY:-localhost,127.0.0.1,::1}"

  prepare_wheels
  if [[ "${AEGIS_USE_PUBLIC_PYPI:-0}" != 1 ]]; then
    if ensure_proxy; then
      export VPYTHON_AR_URL="$PROXY_URL"
    elif [[ -n "${AEGIS_VPYTHON_WHEEL_ARCH:-}" || "${AEGIS_RESTART_PYPI_PROXY:-0}" == 1 ]]; then
      return 1
    fi
  fi

  echo "VPYTHON_AR_URL=$VPYTHON_AR_URL"
  echo "NO_PROXY=$NO_PROXY"
}

if [[ "${AEGIS_FIX_VPYTHON_SOURCE_ONLY:-0}" != "1" ]]; then
  main "$@"
fi
