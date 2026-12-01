#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TEST_ROOT="$(mktemp -d "${TMPDIR:-/tmp}/aegis-android-package-guards.XXXXXX")"
trap 'rm -rf "$TEST_ROOT"' EXIT

fail() {
  printf 'FAIL: %s\n' "$1" >&2
  exit 1
}

expect_failure() {
  local label="$1"
  local expected="$2"
  local output
  shift 2
  if output="$("$@" 2>&1)"; then
    fail "$label"
  fi
  if [[ "$output" != *"$expected"* ]]; then
    printf 'FAIL: %s（未命中预期门=%s，实际=%s）\n' \
      "$label" "$expected" "$output" >&2
    exit 1
  fi
}

FAKE_BIN="$TEST_ROOT/fake-bin"
mkdir -p "$FAKE_BIN"
cat > "$FAKE_BIN/node" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
touch "$FAKE_NODE_REACHED"
if [[ "${FAKE_NODE_MODE:-fail}" == "fail" ]]; then
  echo "FAKE_NODE_STOP" >&2
  exit 23
fi
if [[ "$2" == --phase && "$3" == verify ]]; then exit 0; fi
output=""
while [[ "$#" -gt 0 ]]; do
  if [[ "$1" == "--output" ]]; then
    output="$2"
    shift 2
  else
    shift
  fi
done
[[ -n "$output" ]]
printf '{"kind":"test-identity"}\n' > "$output"
printf '%064d  %s\n' 0 "$(basename "$output")" > "$output.sha256"
EOF
chmod +x "$FAKE_BIN/node"

PACKAGE_ROOT="$TEST_ROOT/chromium"
PACKAGE_OUT="$PACKAGE_ROOT/src/out/AegisAndroid"
APK_SRC="$PACKAGE_OUT/apks/ChromePublic.apk"
mkdir -p "$(dirname "$APK_SRC")"
printf 'representative-apk\n' > "$APK_SRC"
fake_build_manifest() {
  mkdir -p "$1/.aegis"
  printf '{}\n' > "$1/.aegis/build-manifest.json"
  printf '%064d  build-manifest.json\n' 0 > "$1/.aegis/build-manifest.json.sha256"
}
fake_build_manifest "$PACKAGE_OUT"

expect_failure "package:android 接受了路径穿越版本" \
  "Unsafe Android package version path component" \
  env CHROMIUM_ROOT="$PACKAGE_ROOT" \
    AEGIS_PACKAGE_VERSION='../escape' \
    DIST_DIR="$TEST_ROOT/version-dist" \
    bash "$SCRIPT_DIR/package-android.sh"
[[ ! -e "$TEST_ROOT/version-dist" ]] || fail "版本路径负例创建了 dist"

OUTSIDE_OUT="$TEST_ROOT/outside-out"
mkdir -p "$OUTSIDE_OUT/apks"
printf 'outside-apk\n' > "$OUTSIDE_OUT/apks/ChromePublic.apk"
expect_failure "package:android 接受了 checkout 外 OUT_DIR" \
  "Android package OUT_DIR must be a strict child" \
  env CHROMIUM_ROOT="$PACKAGE_ROOT" \
    OUT_DIR="$OUTSIDE_OUT" \
    DIST_DIR="$TEST_ROOT/outside-dist" \
    bash "$SCRIPT_DIR/package-android.sh"
[[ ! -e "$TEST_ROOT/outside-dist" ]] || fail "非法 OUT 负例创建了 dist"

expect_failure "打包将共享源码锁当成发布目录" "DIST_DIR must not overlap an Android build or package lock" \
  env CHROMIUM_ROOT="$PACKAGE_ROOT" DIST_DIR="$PACKAGE_ROOT/.aegis-ci-lock" \
    bash "$SCRIPT_DIR/package-android.sh"
[[ ! -e "$PACKAGE_ROOT/.aegis-ci-lock" ]] || fail "非法 dist 创建了源码锁"

# Exercise the same directory through two mounts when the test namespace permits it.
if command -v unshare >/dev/null && unshare --mount --propagation private true 2>/dev/null; then
  alias_root="$TEST_ROOT/bound-producer"
  mkdir "$alias_root"
  expect_failure "发布目录通过绑定挂载占用了源码锁" "DIST_DIR must not overlap an Android build or package lock" \
    unshare --mount --propagation private bash -c '
      mount --bind "$1" "$2" || exit 1
      CHROMIUM_ROOT="$1" DIST_DIR="$2/.aegis-ci-lock" bash "$3/package-android.sh"
    ' _ "$PACKAGE_ROOT" "$alias_root" "$SCRIPT_DIR"
  [[ ! -e "$PACKAGE_ROOT/.aegis-ci-lock" ]] || fail "绑定挂载负例遗留了锁"
  mkdir "$alias_root/src"
  expect_failure "源码绑定挂载绕过共享锁" "Another Chromium operation holds the source directory" \
    unshare --mount --propagation private bash -c '
      mount --bind "$1/src" "$2/src" || exit 1
      exec 9<"$1/src"
      python3 "$3/build_processes.py" --lock-source-fd 9 "$1/src" || exit 1
      CHROMIUM_ROOT="$2" DIST_DIR="$4" bash "$3/package-android.sh" 9<&-
    ' _ "$PACKAGE_ROOT" "$alias_root" "$SCRIPT_DIR" "$TEST_ROOT/inode-locked-dist"
  [[ ! -e "$TEST_ROOT/inode-locked-dist" && ! -e "$alias_root/.aegis-ci-lock" ]] ||
    fail "争用绑定挂载的源码锁后留下了发布目录或根锁"
fi

# 预置目标符号链接必须在 node 校验和复制之前被拒绝。
LINK_CASE="$TEST_ROOT/link-case"
LINK_DIST="$LINK_CASE/dist"
LINK_SENTINEL="$LINK_CASE/outside-sentinel"
LINK_NODE="$LINK_CASE/node-reached"
mkdir -p "$LINK_DIST"
printf 'sentinel-before\n' > "$LINK_SENTINEL"
ln -s "$LINK_SENTINEL" "$LINK_DIST/GCSA-aegis.apk"
expect_failure "package:android 接受了既有 APK 符号链接" \
  "Refusing existing Android package output" \
  env PATH="$FAKE_BIN:$PATH" \
    CHROMIUM_ROOT="$PACKAGE_ROOT" \
    DIST_DIR="$LINK_DIST" \
    FAKE_NODE_REACHED="$LINK_NODE" \
    FAKE_NODE_MODE=success \
    bash "$SCRIPT_DIR/package-android.sh"
[[ "$(cat "$LINK_SENTINEL")" == "sentinel-before" ]] || \
  fail "APK 符号链接负例覆盖了树外 sentinel"
[[ ! -e "$LINK_NODE" ]] || fail "APK 符号链接拒绝前调用了 identity"

# identity 失败时不得改变 dist 文件集或现有内容。
FAIL_CASE="$TEST_ROOT/identity-fail-case"
FAIL_DIST="$FAIL_CASE/dist"
FAIL_SENTINEL="$FAIL_DIST/sentinel"
FAIL_NODE="$FAIL_CASE/node-reached"
mkdir -p "$FAIL_DIST"
printf 'preserve\n' > "$FAIL_SENTINEL"
before_sha="$(shasum -a 256 "$FAIL_SENTINEL" | awk '{print $1}')"
expect_failure "package:android identity 失败后仍发布了产物" \
  "FAKE_NODE_STOP" \
  env PATH="$FAKE_BIN:$PATH" \
    CHROMIUM_ROOT="$PACKAGE_ROOT" \
    DIST_DIR="$FAIL_DIST" \
    FAKE_NODE_REACHED="$FAIL_NODE" \
    FAKE_NODE_MODE=fail \
    bash "$SCRIPT_DIR/package-android.sh"
[[ -f "$FAIL_NODE" ]] || fail "identity 失败负例未到达 node"
[[ "$(find "$FAIL_DIST" -mindepth 1 -maxdepth 1 | wc -l | tr -d ' ')" == "1" ]] || \
  fail "identity 失败改变了 dist 文件集"
[[ "$(shasum -a 256 "$FAIL_SENTINEL" | awk '{print $1}')" == "$before_sha" ]] || \
  fail "identity 失败改变了 dist sentinel"
[[ ! -e "$FAIL_CASE/.aegis-android-package.lock" ]] || fail "identity 失败残留了 lock"
[[ -z "$(find "$FAIL_CASE" -maxdepth 1 -name '.aegis-android-package.*' -print -quit)" ]] || \
  fail "identity 失败残留了暂存目录"

# 代表性正常输入应先到达 identity，再发布四个普通文件。
SUCCESS_CASE="$TEST_ROOT/success-case"
SUCCESS_DIST="$SUCCESS_CASE/dist"
SUCCESS_NODE="$SUCCESS_CASE/node-reached"
mkdir -p "$SUCCESS_CASE"
env PATH="$FAKE_BIN:$PATH" \
  CHROMIUM_ROOT="$PACKAGE_ROOT" \
  DIST_DIR="$SUCCESS_DIST" \
  FAKE_NODE_REACHED="$SUCCESS_NODE" \
  FAKE_NODE_MODE=success \
  bash "$SCRIPT_DIR/package-android.sh" >/dev/null
[[ -f "$SUCCESS_NODE" ]] || fail "合法路径未调用 identity"
[[ "$(cat "$SUCCESS_DIST/GCSA-aegis.apk")" == "representative-apk" ]] || \
  fail "代表性 APK 内容不匹配"
[[ "$(find "$SUCCESS_DIST" -mindepth 1 -maxdepth 1 -type f | wc -l | tr -d ' ')" == "4" ]] || \
  fail "合法路径未发布完整 APK 与 identity"
[[ ! -e "$SUCCESS_CASE/.aegis-android-package.lock" ]] || fail "合法路径残留了 lock"

# 发送信号前先完成第一个发布链接，确保回滚能覆盖链接已创建但命令尚未返回的状态。
cat > "$FAKE_BIN/ln" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
/bin/ln "$@"
if [[ -n "${TEST_PKG_OWNER:-}" ]]; then kill -TERM "$TEST_PKG_OWNER"; fi
EOF
chmod +x "$FAKE_BIN/ln"
PUBLISH_CASE="$TEST_ROOT/publish-cancel"
mkdir -p "$PUBLISH_CASE"
publish_rc=0
env PATH="$FAKE_BIN:$PATH" CHROMIUM_ROOT="$PACKAGE_ROOT" DIST_DIR="$PUBLISH_CASE/dist" \
  FAKE_NODE_REACHED="$PUBLISH_CASE/node-reached" FAKE_NODE_MODE=success \
  bash -c 'export TEST_PKG_OWNER=$$; exec bash "$1"' _ "$SCRIPT_DIR/package-android.sh" >/dev/null || publish_rc=$?
[[ "$publish_rc" == "143" ]] || fail "发布过程中未收到 TERM"
[[ ! -e "$PUBLISH_CASE/dist" && ! -e "$PUBLISH_CASE/.aegis-android-package.lock" &&
   ! -e "$PACKAGE_OUT/.aegis/build.lock" ]] || fail "发布中止后留下了产物或锁"
env PATH="$FAKE_BIN:$PATH" CHROMIUM_ROOT="$PACKAGE_ROOT" DIST_DIR="$PUBLISH_CASE/dist" \
  FAKE_NODE_REACHED="$PUBLISH_CASE/node-reached" FAKE_NODE_MODE=success \
  bash "$SCRIPT_DIR/package-android.sh" >/dev/null
[[ -f "$PUBLISH_CASE/dist/GCSA-aegis.apk" ]] || fail "发布中止后无法重试"

# 容器挂载不必叫 src，但仍执行相同的目录与产物安全检查。
MOUNT_SRC="$TEST_ROOT/mounted-checkout"
mkdir -p "$MOUNT_SRC/out/AegisAndroid/apks" "$TEST_ROOT/mounted-case"
printf 'mounted-apk\n' > "$MOUNT_SRC/out/AegisAndroid/apks/ChromePublic.apk"
fake_build_manifest "$MOUNT_SRC/out/AegisAndroid"
env PATH="$FAKE_BIN:$PATH" CHROMIUM_ROOT="$TEST_ROOT" \
  CHROMIUM_SRC="$MOUNT_SRC" DIST_DIR="$TEST_ROOT/mounted-case/dist" \
  FAKE_NODE_REACHED="$TEST_ROOT/mounted-case/node-reached" FAKE_NODE_MODE=success \
  bash "$SCRIPT_DIR/package-android.sh" >/dev/null
[[ "$(cat "$TEST_ROOT/mounted-case/dist/GCSA-aegis.apk")" == "mounted-apk" ]] || \
  fail "容器挂载目录没有被实际采用"
ln -s "$MOUNT_SRC" "$TEST_ROOT/mounted-link"
expect_failure "CHROMIUM_SRC 绕过了符号链接保护" "Chromium source must be a real directory" \
  env CHROMIUM_SRC="$TEST_ROOT/mounted-link" bash "$SCRIPT_DIR/package-android.sh"

check_arm64_build_and_package() (
  unset CHROMIUM_SRC OUT_DIR
  local fixture="$TEST_ROOT/arm64-build-package"
  local browser="$fixture/product/apps/browser"
  local src="$fixture/chromium/src"
  local tools="$fixture/tools"
  mkdir -p "$browser"/{args,ci-pins,config,patches-android/v8,scripts/ci} "$src/v8" "$tools"
  cp "$SCRIPT_DIR"/{aegis-mac-app.mjs,android-build-profile.sh,apply-patches.sh,build-android.sh,build-release.sh,build_processes.py,common.sh,package-android.sh,patch-lineage.mjs,release-contract.py,status.sh,verify-build-source.py,write-build-identity.mjs} "$browser/scripts/"
  cp "$SCRIPT_DIR/ci/candidate.py" "$browser/scripts/ci/"
  cp "$SCRIPT_DIR/../args/aegis-android.gn" "$browser/args/"
  cp "$SCRIPT_DIR/../config/source-identity-excludes" "$browser/config/"
  printf '158.0.8127.89\n' > "$browser/CHROMIUM_VERSION"
  cat > "$fixture/chromium/.gclient" <<'EOF'
target_os = ["linux"] + ["android"]
target_os_only = True
solutions = [{
  "name": "src",
  "url": "https://chromium.googlesource.com" + "/chromium/src",
  "custom_vars": {},
}]
EOF


  init_repo() {
    git -C "$1" init -q
    git -C "$1" config user.name 'Aegis test'
    git -C "$1" config user.email 'aegis@example.invalid'
    git -C "$1" config commit.gpgsign false
  }
  record_patch() {
    local checkout="$1" directory="$2"
    printf 'patched\n' > "$checkout/fixture.txt"
    git -C "$checkout" commit -qam 'fixture patch'
    git -C "$checkout" format-patch -1 --stdout > "$directory/fixture.patch"
    printf 'fixture.patch\n' > "$directory/series"
  }
  init_repo "$src/v8"
  printf 'base\n' > "$src/v8/fixture.txt"
  git -C "$src/v8" add fixture.txt
  git -C "$src/v8" commit -qm 'V8 base'
  local v8_base
  v8_base="$(git -C "$src/v8" rev-parse HEAD)"
  record_patch "$src/v8" "$browser/patches-android/v8"

  init_repo "$src"
  mkdir "$src/fixture-dependency"
  init_repo "$src/fixture-dependency"
  printf 'pinned header\n' > "$src/fixture-dependency/header.h"
  git -C "$src/fixture-dependency" add header.h
  git -C "$src/fixture-dependency" update-index --add --cacheinfo "160000,$v8_base,non-gclient-submodule"
  git -C "$src/fixture-dependency" commit -qm 'Bind fixture dependency'
  git -C "$src" update-index --add --cacheinfo "160000,$(git -C "$src/fixture-dependency" rev-parse HEAD),fixture-dependency"
  mkdir "$src/recursive-dependency"
  init_repo "$src/recursive-dependency"
  printf "vars = {'build_with_chromium': False}\n" > "$src/recursive-dependency/DEPS"
  for path in standalone-only mac-only; do
    git -C "$src/recursive-dependency" update-index --add --cacheinfo "160000,$v8_base,$path"
    git -C "$src/recursive-dependency" config -f .gitmodules "submodule.$path.path" "$path"
  done
  cat >> "$src/recursive-dependency/.gitmodules" <<'EOF'
[submodule "standalone-only"]
  gclient-condition = not build_with_chromium and host_os == "linux"
[submodule "mac-only"]
  gclient-condition = host_os == "mac"
EOF
  git -C "$src/recursive-dependency" add .gitmodules DEPS
  git -C "$src/recursive-dependency" commit -qm 'Bind recursive fixture'
  git -C "$src" update-index --add --cacheinfo "160000,$(git -C "$src/recursive-dependency" rev-parse HEAD),recursive-dependency"
  cat > "$src/DEPS" <<'EOF'
vars = {'build_with_chromium': True}
recursedeps = ['src/recursive-dependency']
EOF
  git -C "$src" add DEPS
  git -C "$src" update-index --add --cacheinfo "160000,$v8_base,platform-only"
  git -C "$src" config -f .gitmodules submodule.platform-only.path platform-only
  git -C "$src" config -f .gitmodules submodule.platform-only.gclient-condition checkout_mac
  git clone -q "$src/v8" "$src/desktop-linux-only"
  git -C "$src/desktop-linux-only" checkout -q --detach "$v8_base"
  git -C "$src" update-index --add --cacheinfo "160000,$v8_base,desktop-linux-only"
  git -C "$src" config -f .gitmodules submodule.desktop-linux-only.path desktop-linux-only
  git -C "$src" config -f .gitmodules submodule.desktop-linux-only.gclient-condition checkout_linux
  git -C "$src" update-index --add --cacheinfo "160000,$v8_base,non-git-mode-only"
  git -C "$src" config -f .gitmodules submodule.non-git-mode-only.path non-git-mode-only
  git -C "$src" config -f .gitmodules submodule.non-git-mode-only.gclient-condition 'checkout_android and not non_git_source'
  git -C "$src" add .gitmodules
  printf '/out/\n/buildtools/\n/third_party/\n' > "$src/.gitignore"
  printf 'base\n' > "$src/fixture.txt"
  git -C "$src" add .gitignore fixture.txt
  git -C "$src" update-index --add --cacheinfo "160000,$v8_base,v8"
  git -C "$src" commit -qm 'Chromium base'
  local chromium_base
  chromium_base="$(git -C "$src" rev-parse HEAD)"
  PYTHONPATH="$browser/scripts" CHROMIUM_ROOT="$fixture/chromium" python3 -B -c 'from ci.candidate import android_sync_record
from pathlib import Path
import sys
print(android_sync_record(Path(sys.argv[1]), "x64", sys.argv[2]))' "$src" "$chromium_base" > "$fixture/chromium/.aegis-android-sync-architecture"
  printf '{"version":"158.0.8127.92","commit":"%s","patchDirectory":"patches-android"}\n' \
    "$chromium_base" > "$browser/ci-pins/android.json"
  record_patch "$src" "$browser/patches-android"
  init_repo "$fixture/product"
  printf '.artifacts/\n' > "$fixture/product/.gitignore"
  git -C "$fixture/product" add apps .gitignore
  git -C "$fixture/product" commit -qm 'Product fixture'

  cat > "$tools/uname" <<'EOF'
#!/bin/sh
case "$1" in
  -m) echo "${TEST_HOST_ARCH:-aarch64}" ;;
  -s) echo Linux ;;
  *) exit 2 ;;
esac
EOF
  cat > "$tools/gn" <<'EOF'
#!/bin/sh
set -eu
case "$1" in
  --version) echo fixture-gn ;;
  format)
    if [ -n "${TEST_GN_FORMAT_MARKER:-}" ]; then touch "$TEST_GN_FORMAT_MARKER"; fi
    cat ;;
  gen)
    mkdir -p "$2"
    printf '%s\n' "$3" | sed '1s/^--args=//' > "$2/args.gn"
    mkdir -p "$2/obj"
    printf '# fixture comment ends in $\nsubninja toolchain.ninja\n' > "$2/build.ninja"
    printf 'include obj/graph$ part.ninja\n' > "$2/toolchain.ninja"
    printf '# original included manifest\n' > "$2/obj/graph part.ninja"
    ;;
  args)
    if [ "${TEST_VERIFY_SET_LOCK:-0}" = 1 ]; then test -d "$CHROMIUM_ROOT/.aegis-ci-lock"; fi
    if grep -Fxq 'aegis_android_internal_access_options = true' "$2/args.gn"; then
      cat <<'JSON'
[{"name":"aegis_android_internal_access_options","default":{"value":"true"}},
 {"name":"aegis_android_access_product_channel","default":{"value":"\"alpha\""}},
 {"name":"android_channel","default":{"value":"\"canary\""}},
 {"name":"chrome_public_manifest_package","default":{"value":"\"com.gcsa.aegis\""}},
 {"name":"host_cpu","default":{"value":"\"x64\""}},{"name":"target_os","default":{"value":"\"android\""}},{"name":"target_cpu","default":{"value":"\"arm64\""}}]
JSON
    else
      cat <<'JSON'
[{"name":"aegis_android_internal_access_options","default":{"value":"false"}},
 {"name":"aegis_android_access_product_channel","default":{"value":"\"unknown\""}},
 {"name":"android_channel","default":{"value":"\"default\""}},
 {"name":"chrome_public_manifest_package","default":{"value":"\"com.gcsa.aegis\""}},
 {"name":"host_cpu","default":{"value":"\"x64\""}},{"name":"target_os","default":{"value":"\"android\""}},{"name":"target_cpu","default":{"value":"\"arm64\""}}]
JSON
    fi
    ;;
  *) exit 2 ;;
esac
EOF
  cat > "$tools/autoninja" <<'EOF'
#!/bin/sh
set -eu
if [ "$1" = --version ]; then echo fixture-ninja; exit 0; fi
test "$1" = -C
test "$3" = -j
if [ -n "${TEST_NINJA_JOBS:-}" ]; then test "$4" = "$TEST_NINJA_JOBS"; fi
out="$2"
shift 4
set -- -C "$out" "$@"
test "$3" = chrome_public_apk
if [ -f "$2/obj/stale-intermediate" ]; then
  echo 'fixture reused an unverified intermediate' >&2
  exit 91
fi
if [ "${TEST_DEFAULT_APK_FAIL:-0}" = 1 ]; then
  echo 'fixture default APK build failed' >&2
  exit 17
fi
if [ -n "${TEST_CANCEL_FIXTURE:-}" ]; then
  # Keep the simulated Ninja alive while its caller holds the lock. Use
  # in-process file operations so cancellation cannot kill a helper mid-trap.
  exec python3 - "$TEST_CANCEL_FIXTURE" <<'PY'
from pathlib import Path
import signal
import sys
import time

root = Path(sys.argv[1])
def cancelled(_signum, _frame):
    (root / "signal").touch()
    while not (root / "release").exists():
        time.sleep(0.05)
    (root / "stopped").touch()
    sys.exit(143)

signal.signal(signal.SIGTERM, cancelled)
(root / "started").touch()
while not (root / "release").exists():
    time.sleep(0.05)
sys.exit(24)
PY
fi
if [ "$#" -eq 4 ] && [ "${TEST_CHANGE_INTERNAL_V8:-0}" = 1 ]; then
  git -C v8 commit --allow-empty -qm 'Concurrent V8 commit'
fi
if [ "$#" -eq 4 ] && [ "${TEST_DIRTY_INTERNAL_GITLINK:-0}" = 1 ]; then
  printf 'changed Chromium dependency\n' > fixture-dependency/header.h
fi
if [ "$#" -eq 4 ] && [ "${TEST_CHANGE_INTERNAL_GN_ARGS:-0}" = 1 ]; then
  printf 'android_override_version_code = "999"\n' >> "$2/args.gn"
fi
if [ "$#" -eq 4 ] && [ "${TEST_INTERNAL_NO_OUTPUT:-0}" = 1 ]; then exit 0; fi
mkdir -p "$2/apks"
printf 'build-to-package APK\n' > "$2/apks/ChromePublic.apk"
if [ "$#" -eq 4 ]; then
  test "$4" = aegis_access_options_test_apk
  printf 'internal product APK\n' > "$2/apks/ChromePublic.apk"
  printf 'instrumentation APK\n' > "$2/apks/AegisAccessOptionsTest.apk"
  printf 'embedded server support APK\n' > "$2/apks/ChromiumNetTestSupport.apk"
fi
printf 'fixture built ChromePublic.apk\n' >> "$2/.ninja_log"
EOF
  cat > "$tools/build-fixture" <<'EOF'
#!/usr/bin/env bash
set -eu
if [[ "${TEST_KEEP_PREVIOUS_ANDROID_BUILD:-0}" != 1 ]]; then
  shopt -s nullglob
  for archive in "$CHROMIUM_ROOT/src/out"/AegisAndroid*/.aegis/previous-build.*; do
    mv "$archive" "$(mktemp -d "$TEST_FIXTURE_ROOT/retired.XXXXXX")/"
  done
fi
exec bash "$TEST_BROWSER_ROOT/scripts/build-android.sh" "$@"
EOF
  export TEST_REAL_NODE="$(command -v node)"
  export TEST_REAL_GIT="$(command -v git)"
  cat > "$tools/node" <<'EOF'
#!/bin/sh
set -eu
if [ -n "${TEST_PACKAGE_NEXT_HEAD:-}" ] && [ "$2" = --phase ] && [ "$3" = snapshot ]; then
  git -C "$TEST_PACKAGE_REPO" checkout -q --detach "$TEST_PACKAGE_NEXT_HEAD"
fi
if [ -n "${TEST_BUILD_NEXT_HEAD:-}" ] && [ "$2" = --phase ] && [ "$3" = begin ]; then
  git -C "$TEST_PACKAGE_REPO" checkout -q --detach "$TEST_BUILD_NEXT_HEAD"
fi
exec "$TEST_REAL_NODE" "$@"
EOF
  cat > "$tools/git" <<'EOF'
#!/bin/sh
set -eu
if [ -n "${TEST_FAIL_PRODUCT_STATUS:-}" ] && [ "$#" -ge 3 ] &&
    [ "$1" = -C ] && [ "$2" -ef "$TEST_FAIL_PRODUCT_STATUS" ] && [ "$3" = status ]; then
  echo 'fixture unreadable product index' >&2
  exit 128
fi
exec "$TEST_REAL_GIT" "$@"
EOF
  local real_file
  real_file="$(command -v file)"
  export TEST_REAL_FILE="$real_file"
  cat > "$tools/file" <<'EOF'
#!/bin/sh
if [ "${TEST_STATUS_AS_APK:-0}" = 1 ] && [ "$1" = -b ]; then
  case "$2" in */ChromePublic.apk) printf 'Android package (APK)\n'; exit 0 ;; esac
fi
exec "$TEST_REAL_FILE" "$@"
EOF
  cat > "$tools/mkdir" <<'EOF'
#!/bin/sh
set -eu
/bin/mkdir "$@"
case "${TEST_CANCEL_LOCK_LEAF:-none}:$1" in
  build:*/build.lock|source:*/.aegis-ci-lock|package:*/.aegis-android-package.lock)
    kill -HUP "$TEST_LOCK_OWNER"
    ;;
esac
EOF
  chmod +x "$tools/"*
  local llvm="$src/third_party/llvm-build/Release+Asserts/bin"
  mkdir -p "$src/buildtools"/{mac,linux64} "$llvm" "$src/third_party/ninja"
  cp "$tools/gn" "$src/buildtools/mac/gn"
  cp "$tools/gn" "$src/buildtools/linux64/gn"
  cp "$tools/autoninja" "$src/third_party/ninja/ninja"
  printf '#!/bin/sh\necho "fixture must use checkout Ninja" >&2\nexit 93\n' > "$tools/autoninja"
  local tool
  for tool in "$llvm/clang" "$llvm/ld64.lld" "$llvm/ld.lld"; do
    printf '#!/bin/sh\necho "fixture tool"\n' > "$tool"
    chmod +x "$tool"
  done
  export CHROMIUM_ROOT="$fixture/chromium" DEPOT_TOOLS_DIR="$tools" PYTHONDONTWRITEBYTECODE=1
  export TEST_FIXTURE_ROOT="$fixture" TEST_BROWSER_ROOT="$browser"
  export PATH="$tools:$PATH" AEGIS_ANDROID_ALLOW_ARM64_HOST=1 AEGIS_ANDROID_MIN_FREE_GB=0
  mkdir -p "$src/out/AegisAndroid/obj"
  printf 'stale intermediate\n' > "$src/out/AegisAndroid/obj/stale-intermediate"
  local linked_root="$fixture/linked-chromium"
  mkdir "$linked_root"
  ln -s "$src" "$linked_root/src"
  expect_failure "默认 APK 构建移动了链接 checkout 的输出" "Android builds require a real Chromium src directory" \
    env CHROMIUM_ROOT="$linked_root" bash "$browser/scripts/build-android.sh"
  [[ -f "$src/out/AegisAndroid/obj/stale-intermediate" && ! -d "$src/out/AegisAndroid/.aegis" ]] || \
    fail "拒绝链接 checkout 前已经更改目标输出"
  mkdir "$CHROMIUM_ROOT/.aegis-ci-lock"
  expect_failure "默认 APK 在源码同步时运行了 GN" "Another Chromium build holds" \
    env TEST_GN_FORMAT_MARKER="$fixture/format-called" bash "$browser/scripts/build-android.sh"
  expect_failure "内部 APK 在源码同步时运行了 GN" "Another Chromium build holds" \
    env TEST_GN_FORMAT_MARKER="$fixture/format-called" bash "$browser/scripts/build-android.sh" --internal-access-options alpha
  [[ ! -e "$fixture/format-called" && ! -e "$src/out/AegisAndroid/.aegis" &&
     ! -e "$src/out/AegisAndroidInternalAlpha" ]] || fail "锁冲突时执行了 GN 或创建了 APK 输出"
  rmdir "$CHROMIUM_ROOT/.aegis-ci-lock"
  git -C "$fixture/product" update-index --skip-worktree apps/browser/scripts/build_processes.py
  printf '\n# changed worker\n' >> "$browser/scripts/build_processes.py"
  worker_diagnostic='Android build driver bytes differ from the product commit: scripts/build_processes.py'
  expect_failure "构建入口接受了未提交的构建进程脚本" "$worker_diagnostic" \
    "$tools/build-fixture"
  expect_failure "内部构建入口接受了未提交的构建进程脚本" "$worker_diagnostic" \
    "$tools/build-fixture" --internal-access-options alpha
  git -C "$fixture/product" update-index --no-skip-worktree apps/browser/scripts/build_processes.py
  git -C "$fixture/product" restore -- apps/browser/scripts/build_processes.py
  local source_arch fixture_node_arch=x64
  source_arch="$(python3 -B -c 'import platform; print(platform.machine().lower())')"
  if [[ "$source_arch" == x86_64 || "$source_arch" == amd64 ]]; then fixture_node_arch=arm64; fi
  cat > "$fixture/producer-node.cjs" <<'NODE'
Object.defineProperty(process, 'arch', { value: process.env.TEST_FIXTURE_NODE_ARCH });
NODE
  CHROMIUM_SRC="$linked_root/src" \
    NODE_OPTIONS="--require=$fixture/producer-node.cjs" TEST_FIXTURE_NODE_ARCH="$fixture_node_arch" \
    NINJA_CORE_ADDITION=-1000000 TEST_NINJA_JOBS=1 "$tools/build-fixture" >/dev/null
  node - "$src/out/AegisAndroid/.aegis/build-input.json" <<'NODE'
const assert = require('node:assert/strict');
const input = require(process.argv[2]);
assert.equal(input.kind, 'aegis-build-input');
assert.equal(input.binding.sourceVerification, 'baseline-comparison');
NODE
  expect_failure "APK 身份终验可跳过补丁重放" "only available for an Android build input" \
    env AEGIS_IDENTITY_TARGET=android node "$browser/scripts/write-build-identity.mjs" \
    --phase finalize --product-commit "$(git -C "$fixture/product" rev-parse HEAD)" --android-source-baseline '{}'
  [[ -n "$(find "$src/out/AegisAndroid/.aegis" -name stale-intermediate -print -quit)" ]] ||
    fail "默认构建未保留旧中间产物"
  grep -Fxq 'host_cpu = "x64"' "$src/out/AegisAndroid/args.gn"
  expect_failure "打包将发布目录用于预检查暂存" "DIST_DIR must not overlap the Android package staging parent" \
    env DIST_DIR="$fixture/product/.artifacts" bash "$browser/scripts/package-android.sh"
  [[ ! -e "$fixture/product/.artifacts" ]] || fail "打包预检查创建了发布目录"
  local android_status status_tools="$fixture/status-tools"
  mkdir "$status_tools"
  cat > "$status_tools/python3" <<'EOF'
#!/usr/bin/env bash
if [[ "$2" == */verify-build-source.py ]]; then
  printf 'replay\n' >> "$TEST_REPLAY_LOG"
fi
exec "$TEST_STATUS_PYTHON" "$@"
EOF
  chmod +x "$status_tools/python3"
  local status_python
  status_python="$(command -v python3)"
  android_status="$(cd "$fixture" && PATH="$status_tools:$PATH" TEST_STATUS_PYTHON="$status_python" \
    TEST_REPLAY_LOG="$fixture/status-replays" CHROMIUM_ROOT=chromium TEST_STATUS_AS_APK=1 \
    bash "$browser/scripts/status.sh" --android)"
  [[ "$android_status" == *'Android Chromium/V8 补丁树与依赖匹配已提交的钉扎'* &&
     "$android_status" == *'Android APK 构建身份与当前源码、构建图及产物摘要一致'* ]] || \
    fail "完整 Android status 未验证 Android pin 和 APK 身份"
  [[ "$(cat "$fixture/status-replays")" == replay ]] || fail "完整 Android status 应只回放一次源码"
  mv "$src/out/AegisAndroid" "$fixture/status-saved-out"
  android_status="$(PATH="$status_tools:$PATH" TEST_STATUS_PYTHON="$status_python" \
    TEST_REPLAY_LOG="$fixture/source-only-replays" bash "$browser/scripts/status.sh" --android)"
  [[ "$(cat "$fixture/source-only-replays")" == replay && "$android_status" == *'Android 产物尚未构建'* ]] ||
    fail "缺少 APK 时 Android status 应独立校验源码"
  mv "$fixture/status-saved-out" "$src/out/AegisAndroid"
  chmod -x "$src/buildtools/linux64/gn"
  expect_failure "Linux status 缺少 GN 仍通过 APK 身份校验" "Android APK 身份验证需要可执行的 GN" \
    env TEST_STATUS_AS_APK=1 bash "$browser/scripts/status.sh" --android
  local desktop_status
  desktop_status="$(TEST_STATUS_AS_APK=1 bash "$browser/scripts/status.sh" --desktop 2>&1 || true)"
  [[ "$desktop_status" == *'Chromium fork 完整性状态'* &&
     "$desktop_status" != *'Android APK 身份验证需要可执行的 GN'* ]] ||
    fail "显式桌面状态检查读取了 Android 产物"
  chmod +x "$src/buildtools/linux64/gn"
  git -C "$fixture/product" update-index --skip-worktree apps/browser/ci-pins/android.json
  sed 's/158\.0\.8127\.92/158.0.8127.99/' "$browser/ci-pins/android.json" > "$fixture/hidden-pin.json"
  cp "$fixture/hidden-pin.json" "$browser/ci-pins/android.json"
  TEST_HOST_ARCH=x86_64 DIST_DIR="$fixture/dist" bash "$browser/scripts/package-android.sh" >/dev/null
  [[ -f "$fixture/dist/GCSA-aegis-0.1.0-chromium-158.0.8127.92-android-arm64.apk" ]] ||
    fail "侧载 APK 名称未采用已提交的 Chromium 版本"
  cmp "$fixture/hidden-pin.json" "$browser/ci-pins/android.json"
  git -C "$fixture/product" update-index --no-skip-worktree apps/browser/ci-pins/android.json
  git -C "$fixture/product" restore -- apps/browser/ci-pins/android.json
  mkdir -p "$src/out/AegisAndroid/obj"
  printf 'stale with a valid manifest\n' > "$src/out/AegisAndroid/obj/stale-intermediate"
  "$tools/build-fixture" >/dev/null
  expect_failure "默认构建无限保留完整构建树" "Move the retained Android APK build archive" \
    env TEST_KEEP_PREVIOUS_ANDROID_BUILD=1 "$tools/build-fixture"
  cmp "$src/out/AegisAndroid/apks/ChromePublic.apk" "$fixture/dist/GCSA-aegis.apk"
  node - "$fixture/dist/"*.build-identity.json "$chromium_base" "$source_arch" "$fixture_node_arch" <<'NODE'
const assert = require('node:assert/strict');
const identity = require(process.argv[2]);
assert.equal(identity.source.chromiumBase, process.argv[3]);
assert.equal(identity.source.chromiumVersion, '158.0.8127.92');
assert.equal(identity.source.patches.method, 'exact-tree-replay');
assert.match(identity.source.dependenciesSha256, /^[0-9a-f]{64}$/u);
assert.equal(identity.build.expectedGnArgsMatch, true);
assert.equal(identity.build.ninjaManifests.fileCount, 3);
assert.equal(identity.build.host.architecture, process.argv[4]);
assert.equal(identity.build.host.nodeArchitecture, process.argv[5]);
assert.equal(identity.qualification, 'diagnostic-only');
assert.equal(identity.binding.trustedBuildAttestation, false);
assert.equal(identity.parentBuild.transform, 'local-apk-copy');
assert.match(identity.source.buildDrivers.find(({name}) => name === 'scripts/build_processes.py').sha256, /^[0-9a-f]{64}$/u);
NODE
  local live_out="$src/out/AegisAndroid"
  local manifest="$live_out/.aegis/build-manifest.json"
  cp "$manifest" "$fixture/original-build-manifest.json"
  printf '# uncommitted build input\n' >> "$browser/CHROMIUM_VERSION"
  expect_failure "普通构建在拒绝脏工作区前移动了现有 APK" "Default Android APKs require a clean product checkout" \
    env TEST_KEEP_PREVIOUS_ANDROID_BUILD=1 "$tools/build-fixture"
  cmp "$manifest" "$fixture/original-build-manifest.json"
  cmp "$live_out/apks/ChromePublic.apk" "$fixture/dist/GCSA-aegis.apk"
  git -C "$fixture/product" restore -- apps/browser/CHROMIUM_VERSION
  cp "$live_out/obj/graph part.ninja" "$fixture/original-included.ninja"
  printf '# changed included manifest\n' >> "$live_out/obj/graph part.ninja"
  expect_failure "打包接受了包含的 Ninja 文件发生变化" "source or generated inputs changed while staging" \
    env DIST_DIR="$fixture/ninja-include-drift-dist" bash "$browser/scripts/package-android.sh"
  [[ ! -e "$fixture/ninja-include-drift-dist" ]] || fail "Ninja graph 漂移后仍发布了 APK"
  cp "$fixture/original-included.ninja" "$live_out/obj/graph part.ninja"
  git -C "$fixture/product" update-index --skip-worktree apps/browser/scripts/build_processes.py
  printf '\n# changed worker\n' >> "$browser/scripts/build_processes.py"
  expect_failure "允许在构建工作脚本改动后侧载" "$worker_diagnostic" \
    env DIST_DIR="$fixture/worker-drift-dist" bash "$browser/scripts/package-android.sh"
  git -C "$fixture/product" update-index --no-skip-worktree apps/browser/scripts/build_processes.py
  git -C "$fixture/product" restore -- apps/browser/scripts/build_processes.py
  local local_dist="$fixture/product/apps/browser/sideload"
  cat > "$fixture/packaging-runtime.cjs" <<'NODE'
const os = require('node:os');
const { syncBuiltinESMExports } = require('node:module');
os.release = () => 'fixture-packaging-kernel';
Object.defineProperty(process, 'version', { value: 'v22.99.0' });
syncBuiltinESMExports();
NODE
  NODE_OPTIONS="--require=$fixture/packaging-runtime.cjs" DIST_DIR="$local_dist" \
    bash "$browser/scripts/package-android.sh" >/dev/null
  cmp "$fixture/dist/GCSA-aegis.apk" "$local_dist/GCSA-aegis.apk"
  node - "$local_dist/"*.build-identity.json "$src/out/AegisAndroid/.aegis/build-manifest.json" <<'NODE'
const assert = require('node:assert/strict');
const snapshot = require(process.argv[2]);
const original = require(process.argv[3]);
assert.deepEqual(snapshot.build.host, original.build.host);
assert.notEqual(snapshot.build.host.node, 'v22.99.0');
NODE
  mv "$local_dist" "$fixture/product-local-dist"
  git -C "$fixture/product" update-index --skip-worktree apps/browser/args/aegis-android.gn
  sed 's/^target_cpu = "arm64"$/target_cpu = "x64"/' "$browser/args/aegis-android.gn" > "$fixture/hidden.gn"
  cp "$fixture/hidden.gn" "$browser/args/aegis-android.gn"
  "$tools/build-fixture" >/dev/null
  grep -Fxq 'target_cpu = "arm64"' "$src/out/AegisAndroid/args.gn" || fail "默认构建使用了隐藏的 x64 目标"
  git -C "$fixture/product" update-index --no-skip-worktree apps/browser/args/aegis-android.gn
  git -C "$fixture/product" restore -- apps/browser/args/aegis-android.gn
  local lock_leaf lock_rc
  for lock_leaf in build source; do
    lock_rc=0
    TEST_CANCEL_LOCK_LEAF="$lock_leaf" bash -c 'export TEST_LOCK_OWNER=$$; exec bash "$1"' _ \
      "$browser/scripts/build-android.sh" > "$fixture/lock-cancel-$lock_leaf.log" 2>&1 || lock_rc=$?
    [[ "$lock_rc" == 129 ]] || fail "锁获取过程中的挂断退出状态错误"
    [[ ! -e "$src/out/AegisAndroid/.aegis/build.lock" && ! -e "$CHROMIUM_ROOT/.aegis-ci-lock" ]] || \
      fail "锁获取过程中的挂断留下了构建锁"
  done
  for lock_leaf in package build source; do
    lock_rc=0
    TEST_CANCEL_LOCK_LEAF="$lock_leaf" DIST_DIR="$fixture/cancel-package" \
      bash -c 'export TEST_LOCK_OWNER=$$; exec bash "$1"' _ \
      "$browser/scripts/package-android.sh" > "$fixture/package-lock-$lock_leaf.log" 2>&1 || lock_rc=$?
    [[ "$lock_rc" == 129 ]] || fail "打包锁获取过程中的挂断退出状态错误"
    [[ ! -e "$src/out/AegisAndroid/.aegis/build.lock" && ! -e "$fixture/.aegis-android-package.lock" &&
       ! -e "$CHROMIUM_ROOT/.aegis-ci-lock" ]] || fail "打包锁获取过程中的挂断留下了锁"
  done
  mkdir "$CHROMIUM_ROOT/.aegis-ci-lock"
  expect_failure "候选任务持锁时仍进行本地编译" "Another Chromium build holds" \
    "$tools/build-fixture"
  [[ -d "$CHROMIUM_ROOT/.aegis-ci-lock" && ! -e "$src/out/AegisAndroid/.aegis/build.lock" ]] || \
    fail "本地编译清理了其他任务的锁或留下了自己的锁"
  expect_failure "同步持锁时仍发布 APK" "Another Chromium build or sync holds" \
    env DIST_DIR="$fixture/sync-locked-dist" bash "$browser/scripts/package-android.sh"
  [[ -d "$CHROMIUM_ROOT/.aegis-ci-lock" && ! -e "$fixture/sync-locked-dist" &&
     ! -e "$src/out/AegisAndroid/.aegis/build.lock" && ! -e "$fixture/.aegis-android-package.lock" ]] || \
    fail "打包改动了其他任务的锁或留下了发布状态"
  rmdir "$CHROMIUM_ROOT/.aegis-ci-lock"
  local product_head alternate_head
  product_head="$(git -C "$fixture/product" rev-parse HEAD)"
  alternate_head="$(git -C "$fixture/product" commit-tree 'HEAD^{tree}' -p HEAD -m 'Concurrent product commit')"
  expect_failure "打包使用了另一提交的身份" "source or generated inputs changed while staging" \
    env TEST_PACKAGE_REPO="$fixture/product" TEST_PACKAGE_NEXT_HEAD="$alternate_head" \
      DIST_DIR="$fixture/moved-product-dist" bash "$browser/scripts/package-android.sh"
  git -C "$fixture/product" checkout -q --detach "$product_head"
  expect_failure "默认构建将另一提交登记为产物身份" "product checkout differs from the Android producer commit" \
    env TEST_PACKAGE_REPO="$fixture/product" TEST_BUILD_NEXT_HEAD="$alternate_head" \
      "$tools/build-fixture"
  git -C "$fixture/product" checkout -q --detach "$product_head"
  expect_failure "Ninja 失败后仍保留默认构建清单" "fixture default APK build failed" \
    env TEST_DEFAULT_APK_FAIL=1 "$tools/build-fixture"
  cp "$fixture/dist/GCSA-aegis.apk" "$src/out/AegisAndroid/apks/ChromePublic.apk"
  expect_failure "失败构建留下的旧 APK 进入侧载" "Missing successful default Android APK build identity" \
    env DIST_DIR="$fixture/stale-dist" bash "$browser/scripts/package-android.sh"
  local cancel_fixture="$fixture/cancel"
  mkdir "$cancel_fixture"
  (
    env TEST_CANCEL_FIXTURE="$cancel_fixture" \
      "$tools/build-fixture" > "$cancel_fixture/build.log" 2>&1 &
    build_pid=$!
    trap 'touch "$cancel_fixture/release"; wait "$build_pid" 2>/dev/null || true' EXIT
    # Source verification and GN generation precede Ninja readiness. Measure
    # cancellation separately, after the worker has installed its handler.
    startup_deadline=$((SECONDS + 60))
    until [[ -e "$cancel_fixture/started" ]]; do
      if ! kill -0 "$build_pid" 2>/dev/null || (( SECONDS >= startup_deadline )); then
        cat "$cancel_fixture/build.log" >&2
        fail "挂断测试中 Ninja 未就绪"
      fi
      sleep 0.05
    done
    kill -HUP "$build_pid"
    for ((attempt = 0; attempt < 160; attempt++)); do
      [[ ! -e "$cancel_fixture/signal" ]] || break
      sleep 0.05
    done
    [[ -e "$cancel_fixture/signal" ]] || fail "挂断没有终止 Ninja"
    [[ -d "$src/out/AegisAndroid/.aegis/build.lock" && ! -e "$cancel_fixture/stopped" ]] || \
      fail "Ninja 尚在工作时构建锁已释放"
    touch "$cancel_fixture/release"
    result=0
    wait "$build_pid" || result=$?
    [[ "$result" == 129 && -e "$cancel_fixture/stopped" ]] || {
      cat "$cancel_fixture/build.log" >&2
      ls -1 "$cancel_fixture" >&2
      fail "挂断未等到 Ninja 停止 (build exit=$result)"
    }
    [[ ! -e "$src/out/AegisAndroid/.aegis/build.lock" ]] || fail "挂断后构建锁未释放"
  )
  "$tools/build-fixture" >/dev/null
  NINJA_CORE_LIMIT=1 TEST_NINJA_JOBS=1 "$tools/build-fixture" --internal-access-options alpha >/dev/null
  local internal_tree="$src/out/AegisAndroidInternalAlpha"
  local writer="$browser/scripts/write-build-identity.mjs"
  mkdir "$CHROMIUM_ROOT/.aegis-ci-lock"
  expect_failure "构建产物校验与在建产物并发" "Another Chromium operation holds" \
    node "$writer" --verify-android-set alpha
  rmdir "$CHROMIUM_ROOT/.aegis-ci-lock"
  TEST_VERIFY_SET_LOCK=1 PATH="$status_tools:$PATH" TEST_STATUS_PYTHON="$status_python" \
    TEST_REPLAY_LOG="$fixture/set-replays" node "$writer" --verify-android-set alpha > "$fixture/acceptance-set.json"
  [[ "$(cat "$fixture/set-replays")" == replay ]] || fail "验收两份清单应共用一次完整源码校验"
  node - "$fixture/acceptance-set.json" "$product_head" <<'NODE'
const assert = require('node:assert/strict');
const report = require(process.argv[2]);
assert.equal(report.productCommit, process.argv[3]);
assert.deepEqual(report.profiles.map(p => [p.profile, p.artifacts.length]), [['default', 1], ['internal-alpha', 3]]);
for (const profile of report.profiles) {
  assert.match(profile.sourceSha256, /^[a-f0-9]{64}$/u);
  assert.equal(profile.sourceSha256, report.profiles[0].sourceSha256);
  assert.match(profile.manifestSha256, /^[a-f0-9]{64}$/u);
  for (const artifact of profile.artifacts) assert.match(artifact.sha256, /^[a-f0-9]{64}$/u);
}
NODE
  # A genuine two-phase diagnostic manifest is inspectable, but cannot certify a device set.
  (
    export AEGIS_IDENTITY_TARGET=android
    out="$src/out/AegisAndroid"
    manifest="$out/.aegis/build-manifest.json"
    apk="$out/apks/ChromePublic.apk"
    lock="$out/.aegis/build.lock"
    mkdir "$lock"
    mv "$manifest" "$fixture/clean-manifest"
    mv "$manifest.sha256" "$fixture/clean-sidecar"
    mv "$apk" "$fixture/clean-default.apk"
    cp -p "$out/.ninja_log" "$fixture/clean-ninja-log"
    touch "$fixture/product/diagnostic-only-input"
    node "$writer" --phase begin --allow-dirty --lock "$lock" --out-dir "$out" --artifact "$apk" \
      --output "$fixture/diagnostic-input.json" >/dev/null
    cp "$fixture/clean-default.apk" "$apk"
    printf 'fixture diagnostic build\n' >> "$out/.ninja_log"
    node "$writer" --phase finalize --lock "$lock" --out-dir "$out" --artifact "$apk" \
      --input "$fixture/diagnostic-input.json" --output "$manifest" >/dev/null
    rmdir "$lock"
    expect_failure "诊断构建被当作设备验收候选" "requires a clean candidate manifest for default" \
      node "$writer" --verify-android-set alpha
    unlink "$fixture/product/diagnostic-only-input"
    mv "$fixture/clean-default.apk" "$apk"
    mv "$fixture/clean-ninja-log" "$out/.ninja_log"
    mv "$fixture/clean-manifest" "$manifest"
    mv "$fixture/clean-sidecar" "$manifest.sha256"
  )
  local pause_dir="$fixture/verify-pause"
  mkdir "$pause_dir"
  cat > "$pause_dir/python3" <<'EOF'
#!/usr/bin/env bash
if [[ "$2" == */verify-build-source.py ]]; then
  exec "$TEST_STATUS_PYTHON" - "$TEST_VERIFY_PAUSE" <<'PYTHON'
from pathlib import Path
import signal
import sys
import time

root = Path(sys.argv[1])
def stop(signum, _frame):
    (root / "signalled").touch()
    while not (root / "release").is_file():
        time.sleep(0.01)
    sys.exit(128 + signum)

signal.signal(signal.SIGTERM, stop)
(root / "started").touch()
while not (root / "release").is_file():
    time.sleep(0.01)
PYTHON
fi
exec "$TEST_STATUS_PYTHON" "$@"
EOF
  chmod +x "$pause_dir/python3"
  (
    PATH="$pause_dir:$PATH" TEST_STATUS_PYTHON="$status_python" TEST_VERIFY_PAUSE="$pause_dir" \
      node "$writer" --verify-android-set alpha > "$pause_dir/report" 2> "$pause_dir/diagnostics" &
    pid=$!
    trap 'touch "$pause_dir/release"; wait "$pid" 2>/dev/null || true' EXIT
    for stage in started signalled; do
      for ((attempt = 0; attempt < 200; attempt++)); do
        [[ ! -e "$pause_dir/$stage" ]] || break
        kill -0 "$pid" 2>/dev/null || break
        sleep 0.05
      done
      [[ -f "$pause_dir/$stage" && -d "$CHROMIUM_ROOT/.aegis-ci-lock" ]] ||
        fail "验收中断未保持校验进程和锁 ($stage)"
      if [[ "$stage" == started ]]; then kill -TERM "$pid"; fi
    done
    touch "$pause_dir/release"
    rc=0
    wait "$pid" || rc=$?
    [[ "$rc" == 143 && ! -s "$pause_dir/report" && ! -e "$CHROMIUM_ROOT/.aegis-ci-lock" ]] ||
      fail "取消验收后仍报告成功或遗留构建锁 (exit=$rc)"
  )
  local marker="$CHROMIUM_ROOT/.aegis-android-sync-architecture" mounted="$fixture/mounted-checkout"
  PYTHONPATH="$browser/scripts" python3 -B -c 'from ci.candidate import android_sync_record
from pathlib import Path
import sys
print(android_sync_record(Path(sys.argv[1]), "x64", sys.argv[2]))' "$src" "$chromium_base" > "$marker"
  mv "$src" "$mounted"
  CHROMIUM_SRC="$mounted" DIST_DIR="$fixture/real-mounted-dist" bash "$browser/scripts/package-android.sh" >/dev/null
  cmp "$mounted/out/AegisAndroid/apks/ChromePublic.apk" "$fixture/real-mounted-dist/GCSA-aegis.apk"
  mkdir "$fixture/container"
  mv "$mounted" "$fixture/container/src"
  CHROMIUM_SRC="$fixture/container/src" TEST_VERIFY_SET_LOCK=1 node "$writer" --verify-android-set alpha >/dev/null
  mv "$fixture/container/src" "$src"
  local test_apk="$internal_tree/apks/AegisAccessOptionsTest.apk"
  cp -p "$test_apk" "$fixture/saved-test.apk"
  printf 'changed test payload\n' >> "$test_apk"
  expect_failure "专用测试 APK 变更后仍接受构建产物" "artifact evidence mismatch" \
    node "$writer" --verify-android-set alpha
  cp -p "$fixture/saved-test.apk" "$test_apk"
  local support_apk="$internal_tree/apks/ChromiumNetTestSupport.apk"
  mv "$support_apk" "$fixture/saved-support.apk"
  expect_failure "缺少测试服务器 APK 时仍通过设备测试校验" "ChromiumNetTestSupport.apk" \
    node "$writer" --verify-android-set alpha
  printf 'different support build\n' > "$support_apk"
  expect_failure "测试服务器 APK 被替换后仍通过设备测试校验" "artifact evidence mismatch" \
    node "$writer" --verify-android-set alpha
  mv "$fixture/saved-support.apk" "$support_apk"
  git -C "$fixture/product" checkout -q --detach "$alternate_head"
  "$tools/build-fixture" >/dev/null
  expect_failure "内部包仍来自上一产品提交时接受了构建产物" "current build inputs do not match" \
    node "$writer" --verify-android-set alpha
  git -C "$fixture/product" checkout -q --detach "$product_head"
  "$tools/build-fixture" >/dev/null
  mkdir -p "$internal_tree/obj"
  printf 'stale internal intermediate\n' > "$internal_tree/obj/stale-intermediate"
  "$tools/build-fixture" --internal-access-options alpha >/dev/null
  [[ -n "$(find "$internal_tree/.aegis" -name stale-intermediate -print -quit)" ]] ||
    fail "内部构建未归档旧中间产物"
  local internal_args="$src/out/AegisAndroidInternalAlpha/args.gn"
  cp "$internal_args" "$fixture/gn-args-before"
  expect_failure "内部 APK 使用了编译期间变更的 GN 参数" "Internal Android APK GN arguments changed during compilation" \
    env TEST_CHANGE_INTERNAL_GN_ARGS=1 "$tools/build-fixture" --internal-access-options alpha
  cp "$fixture/gn-args-before" "$internal_args"
  local v8_head
  v8_head="$(git -C "$src/v8" rev-parse HEAD)"
  expect_failure "内部 APK 构建期间更换 V8 提交后仍报告成功" "build inputs changed after begin" \
    env TEST_CHANGE_INTERNAL_V8=1 "$tools/build-fixture" --internal-access-options alpha
  git -C "$src/v8" checkout -q --detach "$v8_head"
  expect_failure "内部 APK 使用了构建期间修改的 Chromium 依赖" "Android source or Git dependencies differ from the pinned checkout" \
    env TEST_DIRTY_INTERNAL_GITLINK=1 "$tools/build-fixture" --internal-access-options alpha
  git -C "$src/fixture-dependency" restore -- header.h
  mv "$src/fixture-dependency" "$fixture/required-source"
  expect_failure "内部 APK 可以缺少无条件 Chromium 依赖" "Missing required Android Git dependency" \
    "$tools/build-fixture" --internal-access-options alpha
  mv "$fixture/required-source" "$src/fixture-dependency"
  "$tools/build-fixture" --internal-access-options alpha >/dev/null
  local internal_out="$src/out/AegisAndroidInternalAlpha"
  mv "$internal_out/apks" "$fixture/internal-apks"
  ln -s "$src/out/AegisAndroid/apks" "$internal_out/apks"
  expect_failure "内部构建可以写入默认 APK 目录" "Android APK build paths must not use symlinks" \
    "$tools/build-fixture" --internal-access-options alpha
  cmp "$fixture/dist/GCSA-aegis.apk" "$src/out/AegisAndroid/apks/ChromePublic.apk"
  unlink "$internal_out/apks"
  mv "$fixture/internal-apks" "$internal_out/apks"
  printf '\n# dirty product input\n' >> "$browser/args/aegis-android.gn"
  expect_failure "内部构建接受了未提交的 GN 模板" "Internal Android APKs require a clean product checkout" \
    "$tools/build-fixture" --internal-access-options alpha
  git -C "$fixture/product" restore -- apps/browser/args/aegis-android.gn
  expect_failure "Git 无法读取产品索引时仍接受内部构建" "fixture unreadable product index" \
    env TEST_FAIL_PRODUCT_STATUS="$fixture/product" "$tools/build-fixture" --internal-access-options alpha
  expect_failure "内部构建接受了上一轮的 APK" "Internal Android build did not produce" \
    env TEST_INTERNAL_NO_OUTPUT=1 "$tools/build-fixture" --internal-access-options alpha
  "$tools/build-fixture" --internal-access-options alpha >/dev/null
  cp "$src/out/AegisAndroidInternalAlpha/args.gn" "$src/out/AegisAndroid/args.gn"
  expect_failure "标准目录中的内部 GN 配置被接受" "does not semantically match" \
    env DIST_DIR="$fixture/internal-args-dist" bash "$browser/scripts/package-android.sh"
  [[ ! -e "$fixture/internal-args-dist" ]] || fail "内部 GN 配置负例生成了侧载包"

  # Regenerate the internal graph as default while leaving its old APK intact.
  local aegis_default_args
  aegis_default_args="$(bash "$browser/scripts/android-build-profile.sh" \
    --default-args "$browser/args/aegis-android.gn" aarch64)"
  gn gen "$src/out/AegisAndroidInternalAlpha" --args="$aegis_default_args"
  expect_failure "内部目录中的旧 APK 被接受为默认侧载包" "requires the canonical out/AegisAndroid" \
    env OUT_DIR="$src/out/AegisAndroidInternalAlpha" DIST_DIR="$fixture/internal-dist" \
    bash "$browser/scripts/package-android.sh"
  [[ ! -e "$fixture/internal-dist" ]] || fail "内部目录负例生成了侧载包"

  rm "$src/out/AegisAndroid/build.ninja"
  TEST_HOST_ARCH=x86_64 "$tools/build-fixture" >/dev/null
  if grep -Fq 'host_cpu =' "$src/out/AegisAndroid/args.gn"; then
    fail "原生 x64 构建写入了模拟宿主参数"
  fi
  DIST_DIR="$fixture/native-dist" bash "$browser/scripts/package-android.sh" >/dev/null
  cmp "$src/out/AegisAndroid/apks/ChromePublic.apk" "$fixture/native-dist/GCSA-aegis.apk"
  local prior_internal_args="$fixture/prior-internal-args.gn"
  cp "$internal_tree/args.gn" "$prior_internal_args"
  sed -E 's/^android_override_version_name = .*/android_override_version_name = "Ver 2.0 (900)"/;
    s/^android_override_version_code = .*/android_override_version_code = "2000000900"/' \
    "$browser/args/aegis-android.gn" > "$fixture/bumped.gn"
  cp "$fixture/bumped.gn" "$browser/args/aegis-android.gn"
  git -C "$fixture/product" commit -qam 'Bump Android fixture version'
  "$tools/build-fixture" --internal-access-options alpha >/dev/null
  grep -Fxq 'android_override_version_code = "2000000900"' "$internal_tree/args.gn" || \
    fail "内部构建未采用升级后的提交版本"
  local prior_internal
  prior_internal="$(find "$internal_tree/.aegis" -name args.gn -print -quit)"
  cmp "$prior_internal_args" "$prior_internal"
)

check_sync_architecture_marker() (
  local sync_checkout="$TEST_ROOT/sync-checkout"
  local script_root="$TEST_ROOT/sync-product/apps/browser"
  local marker="$sync_checkout/.aegis-android-sync-architecture"
  local lock="$sync_checkout/.aegis-ci-lock"
  mkdir -p "$sync_checkout" "$script_root/scripts/ci" "$script_root/bin" "$script_root/ci-pins"
  cp "$SCRIPT_DIR"/{fetch-chromium.sh,enable-android-gclient.sh,build_processes.py,release-contract.py} "$script_root/scripts/"
  cp "$SCRIPT_DIR/ci/candidate.py" "$script_root/scripts/ci/"
  local seed="$script_root/seed"
  git init -q "$seed"
  git -C "$seed" -c user.name=Fixture -c user.email=fixture@example.invalid \
    commit --allow-empty --no-gpg-sign -qm "Cold Chromium pin"
  export TEST_SYNC_ORIGIN="$seed"
  export TEST_SYNC_PIN="$(git -C "$seed" rev-parse HEAD)"
  printf '{"version":"158.0.8127.92","commit":"%s"}\n' "$TEST_SYNC_PIN" > "$script_root/ci-pins/android.json"
  git init -q "$script_root"
  git -C "$script_root" config user.name Fixture
  git -C "$script_root" config user.email fixture@example.invalid
  git -C "$script_root" add ci-pins/android.json
  git -C "$script_root" commit -qm 'Initial Android sync pin'
  printf '{}\n' > "$script_root/ci-pins/android.json"
  printf '%s\n' '/fixtures/desktop-checkout' > "$script_root/checkout-path"
  cat > "$script_root/scripts/common.sh" <<'EOF'
ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
MARKER="$ROOT_DIR/checkout-path"
COMMIT_FILE="$ROOT_DIR/CHROMIUM_COMMIT"
VERSION_FILE="$ROOT_DIR/CHROMIUM_VERSION"
read_pinned_value() { cat "$1"; }
CHROMIUM_ROOT="${CHROMIUM_ROOT:-${TEST_IMPLICIT_CHROMIUM_ROOT:-}}"
export CHROMIUM_ROOT
CHROMIUM_SRC_URL=https://example.invalid/chromium
ensure_depot_tools_on_path() { export PATH="$ROOT_DIR/bin:$PATH"; }
configure_git_for_chromium_fetch() { :; }
EOF
  cat > "$script_root/scripts/fix-vpython-network.sh" <<'EOF'
# Both the read-only host probe and the mutating sync use this setup.
# The gclient fixture below checks marker invalidation at the actual sync.
if [[ -n "${TEST_WHEEL_CANCEL:-}" ]]; then
  prepare_wheels() { exec "$TEST_SYNC_REAL_PYTHON" "$TEST_WHEEL_CANCEL/worker.py"; }
  if [[ "${AEGIS_FIX_VPYTHON_SOURCE_ONLY:-0}" != 1 ]]; then run_sync_wheel_preparation; fi
fi
test -d "$CHROMIUM_ROOT/.aegis-ci-lock"
if [[ -n "${TEST_COLD_PROBE:-}" && -e "$TEST_COLD_PROBE/cached" ]]; then
  touch "$TEST_COLD_PROBE/repaired"
fi
EOF
  cat > "$script_root/bin/uname" <<'EOF'
#!/bin/sh
case "$1" in
  -s) echo "${TEST_RUNNER_OS:-Linux}" ;;
  -m) echo "${TEST_RUNNER_ARCH:-x86_64}" ;;
  *) exit 2 ;;
esac
EOF
  printf '#!/bin/sh\nexit 0\n' > "$script_root/bin/gperf"
  cat > "$script_root/bin/vpython3" <<'EOF'
#!/bin/sh
set -eu
test "$1" = "$(dirname "$0")/detect_host_arch.py"
if [ -n "${TEST_COLD_PROBE:-}" ] && [ ! -e "$TEST_COLD_PROBE/repaired" ]; then
  touch "$TEST_COLD_PROBE/cached"
  exit 23
fi
printf '%s\n' "${TEST_GCLIENT_ARCH:-x64}"
EOF
  cat > "$script_root/bin/sleep" <<'EOF'
#!/bin/sh
[ -n "${TEST_COLD_PROBE:-}" ] || exec /bin/sleep "$@"
EOF
  local real_python
  real_python="$(command -v python3)"
  export TEST_SYNC_REAL_PYTHON="$real_python"
  cat > "$script_root/bin/python3" <<'EOF'
#!/bin/sh
if [ "${TEST_NATIVE_SUPERVISOR:-1}" = 0 ] && [ "${2:-}" = --check-supervisor ]; then exit 22; fi
exec "$TEST_SYNC_REAL_PYTHON" "$@"
EOF
  cat > "$script_root/bin/emulated-gclient" <<'EOF'
#!/bin/sh
printf '%s\n' "$1" >> "$TEST_GCLIENT_RUNNER_LOG"
exec "$@"
EOF
  cat > "$script_root/bin/gclient" <<'EOF'
#!/bin/sh
set -eu
test "$1" = sync
shallow=0
config="${GCLIENT_FILE:-.gclient}"
for arg do
  if [ "$arg" = --no-history ]; then shallow=1; fi
  case "$arg" in
    --gclientfile=*/*) exit 2 ;;
    --gclientfile=*) config="${arg#*=}" ;;
  esac
  revision="$arg"
done
if [ -n "${TEST_DESKTOP_CONFIG:-}" ]; then
  test "$shallow" = 0
  test "$config" = "$TEST_DESKTOP_CONFIG"
  printf '%s\n' "$config" > "$CHROMIUM_ROOT/synced-config"
  (
    /bin/sleep 0.3
    test -d "$CHROMIUM_ROOT/.aegis-ci-lock" && touch "$CHROMIUM_ROOT/hook-complete"
  ) &
  exit 0
fi
test "$shallow" = 1
test "$config" = .gclient
test "$revision" = "src@${TEST_SYNC_PIN:-0000000000000000000000000000000000000000}"
test ! -e "$CHROMIUM_ROOT/.aegis-android-sync-architecture"
test -d "$CHROMIUM_ROOT/.aegis-ci-lock"
if [ "${TEST_MISSING_SYNC_SOURCE:-0}" = 1 ]; then exit 0; fi
if [ "${TEST_SYNC_RESULT:-0}" != 0 ]; then exit "$TEST_SYNC_RESULT"; fi
if [ ! -e "$CHROMIUM_ROOT/src/.git" ]; then
  git clone -q "$TEST_SYNC_ORIGIN" "$CHROMIUM_ROOT/src"
fi
if [ "$(git -C "$CHROMIUM_ROOT/src" rev-parse HEAD)" != "$TEST_SYNC_PIN" ]; then
  git -C "$CHROMIUM_ROOT/src" checkout --detach "$TEST_SYNC_PIN" >/dev/null
fi
if [ -n "${TEST_SYNC_CANCEL:-}" ]; then
  stop() {
    touch "$TEST_SYNC_CANCEL/signaled"
    while [ ! -e "$TEST_SYNC_CANCEL/release" ]; do sleep 0.05; done
    exit 143
  }
  trap stop TERM
  touch "$TEST_SYNC_CANCEL/started"
  while [ ! -e "$TEST_SYNC_CANCEL/release" ]; do sleep 0.05; done
fi
exit "${TEST_SYNC_RESULT:-0}"
EOF
  chmod +x "$script_root/bin/"*
  local aliased_config
  aliased_config=$'mobile = target_os = []\nmobile += ["android"]'
  printf '%s\n' "$aliased_config" > "$sync_checkout/.gclient"
  expect_failure "Android 别名配置进入桌面引导" "Unsupported gclient selection alias" \
    env CHROMIUM_ROOT="$sync_checkout" bash "$script_root/scripts/fetch-chromium.sh"
  [[ "$(cat "$sync_checkout/.gclient")" == "$aliased_config" &&
     "$(cat "$script_root/checkout-path")" == /fixtures/desktop-checkout &&
     ! -e "$sync_checkout/src" && ! -e "$marker" && ! -e "$lock" ]] || \
    fail "拒绝别名时更改了 checkout 或标记"

  printf 'target_os = ("android")\n' > "$sync_checkout/.gclient"
  cp "$sync_checkout/.gclient" "$script_root/mistyped-gclient"
  expect_failure "错误类型的 Android 配置进入桌面引导" "Expected a list or tuple of strings for gclient target_os" \
    env CHROMIUM_ROOT="$sync_checkout" bash "$script_root/scripts/fetch-chromium.sh"
  cmp "$sync_checkout/.gclient" "$script_root/mistyped-gclient"
  [[ "$(cat "$script_root/checkout-path")" == /fixtures/desktop-checkout &&
     ! -e "$sync_checkout/src" && ! -e "$marker" && ! -e "$lock" ]] || \
    fail "拒绝错误配置类型时更改了 checkout 或标记"

  printf 'x86_64\n' > "$marker"
  for bad in --andriod-sync --unexpected; do
    expect_failure "未知同步选项进入了默认 fetch" "Usage: fetch-chromium.sh" \
      env CHROMIUM_ROOT="$sync_checkout" bash "$script_root/scripts/fetch-chromium.sh" "$bad"
  done
  expect_failure "同步接受了额外参数" "Usage: fetch-chromium.sh" \
    env CHROMIUM_ROOT="$sync_checkout" bash "$script_root/scripts/fetch-chromium.sh" --android-sync extra
  [[ "$(cat "$marker")" == x86_64 && ! -e "$lock" ]] || fail "未知选项改变了同步状态"
  printf "target_os = [] # Android: android\n" > "$sync_checkout/.gclient"
  expect_failure "Android 同步把注释当作依赖选择" "Android dependencies require checkout_android" \
    env CHROMIUM_ROOT="$sync_checkout" bash "$script_root/scripts/fetch-chromium.sh" --android-sync
  [[ "$(cat "$marker")" == x86_64 && ! -e "$lock" ]] || fail "被拒绝的同步更改了 checkout 状态"
  local valid_config
  valid_config=$'solutions = [{"name": "src"}]\ntarget_os = ["android"]'
  printf "solutions = [{'name': 'wrong'}]\ntarget_os = ['android']\n" > "$sync_checkout/.gclient"
  expect_failure "接受了没有 src 的 Android 配置" "Android sync requires exactly one src solution" \
    env CHROMIUM_ROOT="$sync_checkout" bash "$script_root/scripts/fetch-chromium.sh" --android-sync
  printf "solutions = [{'name': 'src'}, {'name': 'other'}]\ntarget_os = ['android']\n" > "$sync_checkout/.gclient"
  expect_failure "Android 同步接受额外 checkout" "exactly one src solution as the only checkout" \
    env CHROMIUM_ROOT="$sync_checkout" bash "$script_root/scripts/fetch-chromium.sh" --android-sync
  [[ "$(cat "$marker")" == x86_64 && ! -e "$sync_checkout/src" && ! -e "$lock" ]] || \
    fail "拒绝额外 checkout 后更改了同步状态"
  printf "solutions = [{'name': 'src'}, {'name': 'other', 'custom_vars': {'checkout_android': True}}]\n" > "$sync_checkout/.gclient"
  cp "$sync_checkout/.gclient" "$script_root/mixed-gclient"
  expect_failure "额外 solution 的 Android 选择进入桌面引导" "exactly one src solution as the only checkout" \
    env CHROMIUM_ROOT="$sync_checkout" bash "$script_root/scripts/fetch-chromium.sh"
  cmp "$sync_checkout/.gclient" "$script_root/mixed-gclient"
  [[ "$(cat "$marker")" == x86_64 && ! -e "$sync_checkout/src" && ! -e "$lock" ]] || \
    fail "拒绝混合 checkout 后更改了同步状态"
  printf "solutions = [{'name': 'src', 'custom_vars': {'host_cpu': 'arm64'}}]\ntarget_os = ['android']\n" > "$sync_checkout/.gclient"
  expect_failure "允许本地覆盖使 Android 工具包被跳过" "Android sync requires host_cpu=x64" \
    env CHROMIUM_ROOT="$sync_checkout" bash "$script_root/scripts/fetch-chromium.sh" --android-sync
  printf '%s\n' "$valid_config" > "$sync_checkout/.gclient"
  expect_failure "自动识别的 Android checkout 使用了隐式路径" "Android sync requires an explicit CHROMIUM_ROOT" \
    env -u CHROMIUM_ROOT TEST_IMPLICIT_CHROMIUM_ROOT="$sync_checkout" \
      bash "$script_root/scripts/fetch-chromium.sh" --sync-only
  [[ "$(cat "$marker")" == x86_64 && ! -e "$lock" ]] || fail "隐式路径拒绝改动了同步状态"
  mkdir "$script_root/other-checkout"
  ln -s "$script_root/other-checkout" "$sync_checkout/src"
  expect_failure "同步接受了符号链接 src" "Chromium sync requires a real src directory" \
    env CHROMIUM_ROOT="$sync_checkout" bash "$script_root/scripts/fetch-chromium.sh" --android-sync
  [[ "$(cat "$marker")" == x86_64 && ! -e "$lock" ]] || fail "链接源拒绝改动了同步状态"
  unlink "$sync_checkout/src"
  mkdir "$sync_checkout/src"
  printf 'keep this directory\n' > "$sync_checkout/src/local-source"
  expect_failure "Android 同步替换了已有非 Git src" "requires an independent Git checkout or an empty src directory" \
    env CHROMIUM_ROOT="$sync_checkout" bash "$script_root/scripts/fetch-chromium.sh" --android-sync
  grep -Fxq 'keep this directory' "$sync_checkout/src/local-source" || fail "同步拒绝后本地 src 内容丢失"
  [[ "$(cat "$marker")" == x86_64 && ! -e "$lock" ]] || fail "拒绝非 Git src 时更改了同步标记"
  unlink "$sync_checkout/src/local-source"
  rmdir "$sync_checkout/src"
  mkdir "$lock"
  expect_failure "同步未遵守共享源码锁" "Another Chromium build or sync holds" \
    env CHROMIUM_ROOT="$sync_checkout" bash "$script_root/scripts/fetch-chromium.sh" --android-sync
  [[ -d "$lock" && "$(cat "$marker")" == x86_64 ]] || fail "同步改动了其他任务的状态"
  rmdir "$lock"
  expect_failure "非 Linux 主机同步了 Android checkout" "Android checkout sync requires Linux" \
    env CHROMIUM_ROOT="$sync_checkout" TEST_RUNNER_OS=Darwin \
      bash "$script_root/scripts/fetch-chromium.sh" --sync-only
  expect_failure "不支持子进程回收的宿主进入同步" "needs a native Linux Python supervisor" \
    env CHROMIUM_ROOT="$sync_checkout" TEST_NATIVE_SUPERVISOR=0 \
      bash "$script_root/scripts/fetch-chromium.sh" --android-sync
  [[ "$(cat "$marker")" == x86_64 && ! -e "$lock" ]] || fail "不支持的主机更改了同步状态"
  expect_failure "失败的同步保留了旧架构记录" "gclient sync failed after 1 attempts" \
    env CHROMIUM_ROOT="$sync_checkout" TEST_SYNC_RESULT=23 GCLIENT_MAX_ATTEMPTS=1 bash "$script_root/scripts/fetch-chromium.sh" --android-sync
  [[ ! -e "$marker" && ! -e "$lock" ]] || fail "失败的同步留下了架构记录或锁"
  [[ "$(cat "$script_root/checkout-path")" == /fixtures/desktop-checkout ]] || fail "失败的同步改写了桌面标记"
  expect_failure "gclient 未创建固定 checkout 却登记成功" "did not produce the independent Chromium checkout" \
    env CHROMIUM_ROOT="$sync_checkout" TEST_MISSING_SYNC_SOURCE=1 \
      bash "$script_root/scripts/fetch-chromium.sh" --android-sync
  [[ ! -e "$marker" && ! -e "$lock" ]] || fail "未取得固定 checkout 却保留了同步状态"
  local cold_probe="$script_root/cold-probe"
  mkdir "$cold_probe"
  (
    cd "$TEST_ROOT"
    CHROMIUM_ROOT=sync-checkout TEST_COLD_PROBE="$cold_probe" GCLIENT_MAX_ATTEMPTS=2 \
      AEGIS_ANDROID_GCLIENT_RUNNER="$script_root/bin/emulated-gclient" \
      TEST_GCLIENT_RUNNER_LOG="$cold_probe/commands" bash "$script_root/scripts/fetch-chromium.sh" --android-sync >/dev/null
  )
  [[ "$(cat "$cold_probe/commands")" == $'vpython3\nvpython3\ngclient' ]] || fail "探测与同步未使用同一个模拟入口"
  [[ -e "$cold_probe/repaired" ]] || fail "首次 vpython 失败未重新应用修复"
  [[ ! -e "$lock" ]] || fail "成功的同步没有释放锁"
  [[ "$(cat "$script_root/checkout-path")" == /fixtures/desktop-checkout ]] || fail "成功的同步改写了桌面标记"
  local bound_record
  bound_record="$(cat "$marker")"
  [[ "$bound_record" =~ ^v3[[:space:]]x64[[:space:]][0-9a-f]{40}[[:space:]][0-9]+:[0-9]+[[:space:]][0-9a-f]{64}$ ]] || fail "成功的同步未登记 gclient 架构"
  expect_failure "ARM64 用户空间继续同步没有 DEPS 的冷 checkout" "Android sync requires x64 Linux gclient" \
    env CHROMIUM_ROOT="$sync_checkout" TEST_GCLIENT_ARCH=arm64 \
      bash "$script_root/scripts/fetch-chromium.sh" --android-sync
  [[ "$(cat "$marker")" == "$bound_record" && ! -e "$lock" ]] || fail "宿主探测失败更改了上次成功记录或保留了锁"
  printf 'x64\n' > "$marker"

  local src="$sync_checkout/src"
  printf 'gperf = "infra/3pp/tools/gperf/${{platform}}"\n' > "$src/DEPS"
  git -C "$src" add DEPS
  git -C "$src" -c user.name=Fixture -c user.email=fixture@example.invalid commit --no-gpg-sign -qm "Fixture DEPS"
  local checkout_head
  checkout_head="$(git -C "$src" rev-parse HEAD)"
  printf "target_os = ['android'\n" > "$sync_checkout/.gclient"
  expect_failure "损坏的 Android 配置回退到桌面同步" "Cannot classify Chromium .gclient" \
    env CHROMIUM_ROOT="$sync_checkout" bash "$script_root/scripts/fetch-chromium.sh" --sync-only
  [[ "$(git -C "$src" rev-parse HEAD)" == "$checkout_head" && "$(cat "$marker")" == x64 &&
     ! -e "$lock" && "$(cat "$script_root/checkout-path")" == /fixtures/desktop-checkout ]] || \
    fail "配置损坏时同步改动了工作树或标记"
  printf '%s\n' "$valid_config" > "$sync_checkout/.gclient"
  git -C "$seed" fetch -q "$src" HEAD
  git -C "$seed" checkout -q --detach FETCH_HEAD
  printf '# pinned DEPS revision\n' >> "$seed/DEPS"
  git -C "$seed" -c user.name=Fixture -c user.email=fixture@example.invalid commit --no-gpg-sign -qam "Next pinned DEPS"
  local sync_pin
  sync_pin="$(git -C "$seed" rev-parse HEAD)"
  if git -C "$src" cat-file -e "${sync_pin}^{commit}" 2>/dev/null; then fail "换 pin 前 checkout 已包含新提交"; fi
  printf 'gperf = "infra/3pp/tools/gperf/linux-amd64"\n' > "$src/DEPS"
  git -C "$src" update-index --skip-worktree -- DEPS
  printf '{"version":"158.0.8127.92","commit":"%s"}\n' "$sync_pin" > "$script_root/ci-pins/android.json"
  git -C "$script_root" commit -qam 'Next Android sync pin'
  local expected_record="${bound_record/$TEST_SYNC_PIN/$sync_pin}"
  export TEST_SYNC_PIN="$sync_pin"
  expect_failure "原生 ARM64 同步以缺少 x64 工具的 warm checkout 通过" "Android sync requires x64 Linux gclient" \
    env CHROMIUM_ROOT="$sync_checkout" TEST_GCLIENT_ARCH=arm64 \
      bash "$script_root/scripts/fetch-chromium.sh" --sync-only
  [[ "$(git -C "$src" rev-parse HEAD)" == "$checkout_head" && "$(cat "$marker")" == x64 ]] || fail "不支持的 ARM64 同步改动了 HEAD 或记录"
  expect_failure "无 marker 的 Android .gclient 在 Darwin 上回退到桌面同步" "Android checkout sync requires Linux" \
    env CHROMIUM_ROOT="$sync_checkout" TEST_RUNNER_OS=Darwin \
      bash "$script_root/scripts/fetch-chromium.sh" --sync-only
  local legacy_output
  printf "solutions = [{'name': 'src'}]\ntarget_os = ['mac']\n" > "$sync_checkout/.gclient-desktop"
  # The old remote cannot serve the new pin. Both preflight and gclient must use the selected mirror.
  git -C "$src" remote set-url origin "$script_root/offline-old-mirror"
  printf 'solutions = [{"name":"src","url":"%s@refs/heads/main"}]\ntarget_os=["android"]\n' "$seed" > "$sync_checkout/.gclient"
  legacy_output="$(CHROMIUM_ROOT="$sync_checkout" GCLIENT_FILE=.gclient-desktop \
    bash "$script_root/scripts/fetch-chromium.sh" --sync-only)"
  [[ "$legacy_output" == *'apply-patches.sh --android'* ]] || fail "Android 同步输出了桌面补丁命令"
  [[ "$(git -C "$src" rev-parse HEAD)" == "$sync_pin" ]] || fail "x64 同步未切到 Android pin"
  grep -Fxq "$sync_pin" "$src/.git/shallow" || fail "换 pin 时未保持浅获取"
  grep -Fxq '# pinned DEPS revision' "$src/DEPS" || fail "x64 同步沿用了旧版本 DEPS"
  git -C "$src" show HEAD:DEPS | cmp - "$src/DEPS"
  [[ "$(git -C "$src" ls-files -v DEPS)" == "H DEPS" && "$(cat "$marker")" == "$expected_record" ]] || \
    fail "x64 同步没有恢复原始 DEPS 和索引状态"

  printf '# local edit\n' >> "$src/DEPS"
  expect_failure "同步覆盖了用户的 DEPS 改动" "Refusing to change local Chromium DEPS edits" \
    env CHROMIUM_ROOT="$sync_checkout" bash "$script_root/scripts/fetch-chromium.sh" --android-sync
  grep -Fxq '# local edit' "$src/DEPS" || fail "用户的 DEPS 改动已丢失"
  [[ ! -e "$marker" ]] || fail "被拒绝的同步重新发布了架构"
  git -C "$src" restore -- DEPS

  local stage cancel sync_pid attempt rc
  for stage in gclient wheel; do
    cancel="$script_root/cancel-$stage"
    mkdir "$cancel"
    if [[ "$stage" == wheel ]]; then
      cat > "$cancel/worker.py" <<'PYTHON'
import os, signal, time
from pathlib import Path

root = Path(os.environ['TEST_WHEEL_CANCEL'])
def stop(*args):
    (root / 'signaled').touch()
    while not (root / 'release').exists():
        time.sleep(0.02)
    raise SystemExit(143)
signal.signal(signal.SIGTERM, stop)
(root / 'started').touch()
while not (root / 'release').exists():
    time.sleep(0.02)
PYTHON
      CHROMIUM_ROOT="$sync_checkout" TEST_WHEEL_CANCEL="$cancel" \
        bash "$script_root/scripts/fetch-chromium.sh" --android-sync > "$cancel/log" 2>&1 &
    else
      CHROMIUM_ROOT="$sync_checkout" TEST_SYNC_CANCEL="$cancel" \
        bash "$script_root/scripts/fetch-chromium.sh" --android-sync > "$cancel/log" 2>&1 &
    fi
    sync_pid=$!
    rc=0
    trap 'touch "$cancel/release"; wait "$sync_pid" 2>/dev/null || true' EXIT
    for ((attempt = 0; attempt < 200; attempt++)); do
      [[ -e "$cancel/started" ]] && break
      sleep 0.05
    done
    [[ -e "$cancel/started" ]] || fail "取消同步测试等待 gclient 超时"
    kill -TERM "$sync_pid"
    for ((attempt = 0; attempt < 200; attempt++)); do
      [[ -e "$cancel/signaled" ]] && break
      sleep 0.05
    done
    [[ -e "$cancel/signaled" && -d "$lock" && ! -e "$marker" ]] || fail "取消时没有在持锁状态下停止 gclient"
    touch "$cancel/release"
    wait "$sync_pid" || rc=$?
    trap - EXIT
    [[ "$rc" == 143 && ! -e "$lock" && ! -e "$marker" ]] || fail "取消同步留下了锁或成功架构记录"
  done

  local gperf="$src/third_party/gperf/cipd/bin/gperf"
  mkdir -p "$(dirname "$gperf")" "$lock"
  printf 'prior CIPD gperf\n' > "$gperf"
  printf 'x64\n' > "$marker"
  expect_failure "辅助配置在持锁编译时仍修改了工具" "Another Chromium build or sync holds" \
    env CHROMIUM_ROOT="$sync_checkout" TEST_RUNNER_ARCH=aarch64 PATH="$script_root/bin:$PATH" \
      bash "$script_root/scripts/enable-android-gclient.sh"
  grep -Fxq 'prior CIPD gperf' "$gperf" || fail "辅助配置覆盖了持锁任务的 gperf"
  [[ -d "$lock" && "$(cat "$marker")" == x64 ]] || fail "辅助配置改动了持锁任务的状态"
  rmdir "$lock"
  CHROMIUM_ROOT="$sync_checkout" TEST_RUNNER_ARCH=aarch64 PATH="$script_root/bin:$PATH" \
    bash "$script_root/scripts/enable-android-gclient.sh" >/dev/null
  grep -Fxq 'prior CIPD gperf' "$gperf" || fail "ARM64 宿主替换了 gclient 安装的 gperf"
  [[ -f "$marker" && ! -e "$lock" ]] || fail "未改动配置却清除了同步证据"

  printf "solutions = [{'name': 'src', 'custom_deps': {}}]\ntarget_os = ['android']\n" > "$sync_checkout/.gclient"
  cp "$sync_checkout/.gclient" "$script_root/original-gclient"
  printf 'x64\n' > "$marker"
  local helper_output
  helper_output="$(CHROMIUM_ROOT="$sync_checkout" PATH="$script_root/bin:$PATH" \
    bash "$script_root/scripts/enable-android-gclient.sh" 2>&1)"
  cmp "$script_root/original-gclient" "$sync_checkout/.gclient"
  [[ "$(cat "$marker")" == x64 && ! -e "$lock" && "$helper_output" == *'无法自动补齐'* ]] || \
    fail "辅助配置未修改内容时删除了同步证据或漏报手工配置"

  local desktop="$TEST_ROOT/desktop-sync"
  mkdir "$desktop"
  printf "target_os = ['linux']\n" > "$desktop/.gclient"
  printf "target_os = ['mac']\n" > "$desktop/.gclient-mac"
  cp "$script_root/original-gclient" "$desktop/.gclient-android"
  expect_failure "桌面同步接受了替代 Android 配置" "requires a desktop GCLIENT_FILE" \
    env CHROMIUM_ROOT="$desktop" GCLIENT_FILE=.gclient-android bash "$script_root/scripts/fetch-chromium.sh"
  [[ ! -e "$desktop/src" && ! -e "$desktop/.aegis-ci-lock" ]] || fail "拒绝替代配置时修改了 checkout"
  git clone -q "$seed" "$desktop/src"
  git -C "$desktop/src" rev-parse HEAD > "$script_root/CHROMIUM_COMMIT"
  printf '158.0.8127.92\n' > "$script_root/CHROMIUM_VERSION"
  CHROMIUM_ROOT="$desktop" GCLIENT_FILE=./.gclient-mac TEST_DESKTOP_CONFIG=./.gclient-mac \
    bash "$script_root/scripts/fetch-chromium.sh" --sync-only >/dev/null
  [[ -f "$desktop/hook-complete" && ! -d "$desktop/.aegis-ci-lock" ]] || fail "Linux 桌面同步未持锁等候后台钩子退出"
  grep -Fxq './.gclient-mac' "$desktop/synced-config" || fail "桌面同步未使用已分类的配置"

)

check_sync_architecture_marker
check_arm64_build_and_package
printf 'PASS: Android package path and publish guards\n'
