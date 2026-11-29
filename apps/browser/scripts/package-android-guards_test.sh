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

# 容器挂载不必叫 src，但仍执行相同的目录与产物安全检查。
MOUNT_SRC="$TEST_ROOT/mounted-checkout"
mkdir -p "$MOUNT_SRC/out/AegisAndroid/apks" "$TEST_ROOT/mounted-case"
printf 'mounted-apk\n' > "$MOUNT_SRC/out/AegisAndroid/apks/ChromePublic.apk"
env PATH="$FAKE_BIN:$PATH" CHROMIUM_ROOT="$TEST_ROOT/absent" \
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
  printf 'target_os = ["android"]\n' > "$fixture/chromium/.gclient"

  init_repo() {
    git -C "$1" init -q
    git -C "$1" config user.name 'Aegis test'
    git -C "$1" config user.email 'aegis@example.invalid'
    git -C "$1" config commit.gpgsign false
  }
  add_gitlink() {
    local parent="$1" name="$2" checkout="$1/$2"
    mkdir -p "$checkout"
    init_repo "$checkout"
    printf 'pinned\n' > "$checkout/header.h"
    git -C "$checkout" add header.h
    git -C "$checkout" commit -qm 'Pinned dependency'
    git -C "$parent" update-index --add --cacheinfo "160000,$(git -C "$checkout" rev-parse HEAD),$name"
  }
  record_patch() {
    local checkout="$1" directory="$2"
    printf 'patched\n' > "$checkout/fixture.txt"
    git -C "$checkout" commit -qam 'fixture patch'
    git -C "$checkout" format-patch -1 --stdout > "$directory/fixture.patch"
    printf 'fixture.patch\n' > "$directory/series"
  }
  init_repo "$src/v8"
  add_gitlink "$src/v8" fixture-dependency
  printf 'base\n' > "$src/v8/fixture.txt"
  git -C "$src/v8" add fixture.txt
  git -C "$src/v8" commit -qm 'V8 base'
  local v8_base
  v8_base="$(git -C "$src/v8" rev-parse HEAD)"
  record_patch "$src/v8" "$browser/patches-android/v8"

  init_repo "$src"
  add_gitlink "$src" third_party/fixture-dependency
  printf '/out/\n/buildtools/\n/third_party/\n/build/config/gclient_args.gni\n/build/util/LASTCHANGE\n' > "$src/.gitignore"
  printf 'base\n' > "$src/fixture.txt"
  printf 'infra/3pp/tools/gperf/${{platform}}\n' > "$src/DEPS"
  git -C "$src" add .gitignore fixture.txt DEPS
  git -C "$src" update-index --add --cacheinfo "160000,$v8_base,v8"
  mkdir -p "$src/platform-only-dependency" "$src/third_party/gperf"
  git -C "$src" update-index --add --cacheinfo "160000,$v8_base,platform-only-dependency"
  git -C "$src" update-index --add --cacheinfo "160000,$v8_base,third_party/gperf"
  git -C "$src" commit -qm 'Chromium base'
  local chromium_base
  chromium_base="$(git -C "$src" rev-parse HEAD)"
  printf '{"version":"158.0.8127.92","commit":"%s","patchDirectory":"patches-android"}\n' \
    "$chromium_base" > "$browser/ci-pins/android.json"
  record_patch "$src" "$browser/patches-android"
  rmdir "$src/platform-only-dependency"
  init_repo "$fixture/product"
  git -C "$fixture/product" add apps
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
  format) cat ;;
  gen)
    mkdir -p "$2"
    printf '%s\n' "$3" | sed '1s/^--args=//' > "$2/args.gn"
    printf 'fixture graph\n' > "$2/build.ninja"
    if [ -n "${TEST_SWITCH_PRODUCT_HEAD:-}" ]; then
      git -C "$TEST_PRODUCT_REPO" checkout -q --detach "$TEST_SWITCH_PRODUCT_HEAD"
    fi
    ;;
  args)
    if grep -Fxq 'aegis_android_internal_access_options = true' "$2/args.gn"; then
      cat <<'JSON'
[{"name":"aegis_android_internal_access_options","default":{"value":"true"}},
 {"name":"aegis_android_access_product_channel","default":{"value":"\"alpha\""}},
 {"name":"android_channel","default":{"value":"\"canary\""}},
 {"name":"chrome_public_manifest_package","default":{"value":"\"com.gcsa.aegis\""}},
 {"name":"host_cpu","default":{"value":"\"x64\""}}]
JSON
    else
      cat <<'JSON'
[{"name":"aegis_android_internal_access_options","default":{"value":"false"}},
 {"name":"aegis_android_access_product_channel","default":{"value":"\"unknown\""}},
 {"name":"android_channel","default":{"value":"\"default\""}},
 {"name":"chrome_public_manifest_package","default":{"value":"\"com.gcsa.aegis\""}},
 {"name":"host_cpu","default":{"value":"\"x64\""}}]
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
test "$1" = -j
test "$PYTHONDONTWRITEBYTECODE" = 1
if [ -n "${TEST_NINJA_JOBS:-}" ]; then test "$2" = "$TEST_NINJA_JOBS"; fi
shift 2
test "$1" = -C
test "$3" = chrome_public_apk
test ! -e "$2/obj/old-intermediate.dex"
mkdir -p "$2/apks"
if [ "$#" -eq 4 ]; then
  printf 'internal Alpha APK\n' > "$2/apks/ChromePublic.apk"
  printf 'internal signature\n' > "$2/apks/ChromePublic.apk.idsig"
  if [ "${TEST_MISSING_INSTRUMENTATION:-0}" -eq 0 ]; then
    printf 'instrumentation APK\n' > "$2/apks/AegisAccessOptionsTest.apk"
    printf 'instrumentation signature\n' > "$2/apks/AegisAccessOptionsTest.apk.idsig"
  fi
else
  test ! -e "$2/apks/ChromePublic.apk"
  test ! -e "$2/apks/ChromePublic.apk.idsig"
  printf '%s\n' "${TEST_DEFAULT_APK:-default APK}" > "$2/apks/ChromePublic.apk"
  printf '%s signature\n' "${TEST_DEFAULT_APK:-default APK}" > "$2/apks/ChromePublic.apk.idsig"
  if [ "${TEST_CHANGED_INPUTS:-0}" -eq 1 ]; then
    printf '\n# changed during build\n' >> "$2/args.gn"
  fi
  if [ "${TEST_CHANGED_DEPENDENCY:-0}" -eq 1 ]; then
    git -C v8/fixture-dependency commit --allow-empty -qm 'Changed V8 dependency revision'
  fi
  if [ -n "${TEST_DEPENDENCY_QUARANTINE:-}" ]; then
    mv v8/fixture-dependency "$TEST_DEPENDENCY_QUARANTINE"
  fi
  if [ "${TEST_CHANGE_AAPT2:-0}" -eq 1 ]; then
    printf 'aapt2 build tool changed\n' > third_party/android_build_tools/aapt2/cipd/aapt2
  fi
  if [ -n "${TEST_CANCEL_FIXTURE:-}" ]; then
    finish_cancelled_ninja() {
      touch "$TEST_CANCEL_FIXTURE/signal"
      attempts=240
      while [ ! -e "$TEST_CANCEL_FIXTURE/release" ]; do
        if [ "$attempts" -eq 0 ]; then exit 24; fi
        attempts=$((attempts - 1))
        sleep 0.05
      done
      touch "$TEST_CANCEL_FIXTURE/finished"
      exit 143
    }
    trap finish_cancelled_ninja TERM
    touch "$TEST_CANCEL_FIXTURE/started"
    attempts=240
    while [ ! -e "$TEST_CANCEL_FIXTURE/release" ]; do
      if [ "$attempts" -eq 0 ]; then exit 24; fi
      attempts=$((attempts - 1))
      sleep 0.05
    done
  fi
fi
EOF
  export TEST_REAL_PYTHON="$(command -v python3)"
  cat > "$tools/python3" <<'EOF'
#!/bin/sh
if [ -n "${TEST_RESTORE_PRODUCT_GN:-}" ]; then
  case "$1" in
    */verify-build-source.py)
      git -C "$TEST_RESTORE_PRODUCT_GN" restore -- apps/browser/args/aegis-android.gn ;;
  esac
fi
if [ "${TEST_FAIL_RECEIPT:-0}" -eq 1 ] && [ "$1" = -B ] && [ "$2" = - ]; then
  case "$3" in
    */apks/ChromePublic.apk) echo "simulated receipt write failure" >&2; exit 23 ;;
  esac
fi
exec "$TEST_REAL_PYTHON" "$@"
EOF
  chmod +x "$tools/"*
  local llvm="$src/third_party/llvm-build/Release+Asserts/bin"
  mkdir -p "$src/buildtools"/{mac,linux64} "$llvm" "$src/third_party/ninja"
  cp "$tools/gn" "$src/buildtools/mac/gn"
  cp "$tools/gn" "$src/buildtools/linux64/gn"
  local tool
  cp "$tools/autoninja" "$src/third_party/ninja/ninja"
  for tool in "$llvm/clang" "$llvm/ld64.lld" "$llvm/ld.lld"; do
    printf '#!/bin/sh\necho "fixture tool"\n' > "$tool"
    chmod +x "$tool"
  done
  local aapt2="$src/third_party/android_build_tools/aapt2/cipd/aapt2"
  local java_dependency="$src/third_party/android_deps/cipd/libs/fixture.jar"
  local webui_dependency="$src/third_party/node/node_modules/fixture/bundler.js"
  local chromium_node="$src/third_party/node/linux/node-linux-x64/bin/node"
  local turbine="$src/third_party/turbine/cipd/turbine"
  local libclang="$src/third_party/llvm-libclang/lib/libclang.so"
  local host_python="$src/third_party/cpython3/host/bin/python3"
  local lastchange="$src/build/util/LASTCHANGE"
  mkdir -p "$(dirname "$aapt2")" "$src/build/config" "$(dirname "$java_dependency")" \
    "$(dirname "$webui_dependency")" "$(dirname "$chromium_node")" "$(dirname "$turbine")" "$(dirname "$libclang")" \
    "$(dirname "$host_python")" "$(dirname "$lastchange")" "$src/third_party/gperf/cipd/bin"
  printf 'aapt2 build tool original\n' > "$aapt2"
  printf 'Linux gperf package\n' > "$src/third_party/gperf/cipd/bin/gperf"
  printf 'Java dependency original\n' > "$java_dependency"
  printf 'WebUI dependency original\n' > "$webui_dependency"
  printf 'Chromium Node binary original\n' > "$chromium_node"
  printf 'Turbine compiler original\n' > "$turbine"
  printf 'Rust bindgen libclang original\n' > "$libclang"
  printf 'GN host Python original\n' > "$host_python"
  printf 'LASTCHANGE=original\n' > "$lastchange"
  printf 'checkout_android = true\n' > "$src/build/config/gclient_args.gni"
  export CHROMIUM_ROOT="$fixture/chromium" DEPOT_TOOLS_DIR="$tools" PYTHONDONTWRITEBYTECODE=1
  export PATH="$tools:$PATH" AEGIS_ANDROID_ALLOW_ARM64_HOST=1 AEGIS_ANDROID_MIN_FREE_GB=0
  git -C "$src" update-index --skip-worktree DEPS
  printf 'infra/3pp/tools/gperf/linux-amd64\n' > "$src/DEPS"
  sed 's/^target_cpu = "arm64"$/target_cpu = "x64"/' "$browser/args/aegis-android.gn" > "$fixture/modified.gn"
  cmp -s "$browser/args/aegis-android.gn" "$fixture/modified.gn" && fail "GN 切换夹具未修改目标架构"
  cp "$fixture/modified.gn" "$browser/args/aegis-android.gn"
  NINJA_CORE_ADDITION=-100000 TEST_NINJA_JOBS=1 TEST_RESTORE_PRODUCT_GN="$fixture/product" \
    bash "$browser/scripts/build-android.sh" >/dev/null
  grep -Fxq 'host_cpu = "x64"' "$src/out/AegisAndroid/args.gn"
  grep -Fxq 'target_cpu = "arm64"' "$src/out/AegisAndroid/args.gn"
  TEST_HOST_ARCH=x86_64 DIST_DIR="$fixture/dist" bash "$browser/scripts/package-android.sh" >/dev/null
  cmp "$src/out/AegisAndroid/apks/ChromePublic.apk" "$fixture/dist/GCSA-aegis.apk"
  printf 'Java dependency modified\n' > "$java_dependency"
  expect_failure "Java 依赖变化后仍接受旧 APK 回执" "receipt does not match the staged APK or its source" \
    env DIST_DIR="$fixture/java-dependency-drift-dist" bash "$browser/scripts/package-android.sh"
  printf 'Java dependency original\n' > "$java_dependency"
  printf 'WebUI dependency modified\n' > "$webui_dependency"
  expect_failure "WebUI 工具变化后仍接受旧 APK 回执" "receipt does not match the staged APK or its source" \
    env DIST_DIR="$fixture/webui-dependency-drift-dist" bash "$browser/scripts/package-android.sh"
  printf 'WebUI dependency original\n' > "$webui_dependency"
  printf 'Turbine compiler modified\n' > "$turbine"
  expect_failure "Java 编译器变化后仍接受旧 APK 回执" "receipt does not match the staged APK or its source" \
    env DIST_DIR="$fixture/turbine-drift-dist" bash "$browser/scripts/package-android.sh"
  printf 'Turbine compiler original\n' > "$turbine"
  printf 'Rust bindgen libclang modified\n' > "$libclang"
  expect_failure "宿主 libclang 变化后仍接受旧 APK 回执" "receipt does not match the staged APK or its source" \
    env DIST_DIR="$fixture/libclang-drift-dist" bash "$browser/scripts/package-android.sh"
  printf 'Rust bindgen libclang original\n' > "$libclang"
  printf 'GN host Python modified\n' > "$host_python"
  expect_failure "宿主 Python 变化后仍接受旧 APK 回执" "receipt does not match the staged APK or its source" \
    env DIST_DIR="$fixture/host-python-drift-dist" bash "$browser/scripts/package-android.sh"
  printf 'GN host Python original\n' > "$host_python"
  printf 'LASTCHANGE=modified\n' > "$lastchange"
  expect_failure "同步生成的 LASTCHANGE 变化后仍接受旧 APK 回执" "receipt does not match the staged APK or its source" \
    env DIST_DIR="$fixture/lastchange-drift-dist" bash "$browser/scripts/package-android.sh"
  printf 'LASTCHANGE=original\n' > "$lastchange"
  node - "$fixture/dist/"*.build-identity.json "$chromium_base" <<'NODE'
const assert = require('node:assert/strict');
const identity = require(process.argv[2]);
assert.equal(identity.source.chromiumBase, process.argv[3]);
assert.equal(identity.source.chromiumVersion, '158.0.8127.92');
assert.equal(identity.source.patches.method, 'exact-tree-replay');
assert.equal(identity.build.expectedGnArgsMatch, true);
assert.equal(identity.build.androidProducer.profile, 'default');
assert.equal(identity.build.androidProducer.apkSha256, identity.artifacts[0].sha256);
assert.equal(identity.build.androidProducer.androidDependenciesSha256, identity.source.androidDependenciesSha256);
assert.match(identity.source.androidDependenciesSha256, /^[0-9a-f]{64}$/);
assert.equal(identity.build.androidProducer.androidBuildToolsSha256, identity.source.androidBuildToolsSha256);
assert.match(identity.build.packagingToolchain.gn.sha256, /^[0-9a-f]{64}$/);
assert.equal(identity.build.toolchain, undefined);
NODE
  local default_out="$src/out/AegisAndroid"
  mkdir "$default_out/obj"
  printf 'untrusted old intermediate\n' > "$default_out/obj/old-intermediate.dex"
  cp "$default_out/.aegis-default-apk.json" "$fixture/default-receipt.json"
  cp "$default_out/args.gn" "$fixture/default-args.gn"
  local clean_product alternate_product
  clean_product="$(git -C "$fixture/product" rev-parse HEAD)"
  alternate_product="$(git -C "$fixture/product" commit-tree HEAD^{tree} -p HEAD -m 'Concurrent product commit')"
  expect_failure "生成 GN 期间切换产品提交仍继续编译" "product commit changed during compilation" \
    env TEST_SWITCH_PRODUCT_HEAD="$alternate_product" TEST_PRODUCT_REPO="$fixture/product" \
      bash "$browser/scripts/build-android.sh"
  git -C "$fixture/product" checkout -q --detach "$clean_product"
  test -f "$default_out/obj/old-intermediate.dex"
  expect_failure "构建中替换已安装的 AAPT2 仍签发回执" "build tools changed during compilation" \
    env TEST_CHANGE_AAPT2=1 TEST_DEFAULT_APK=unexpected bash "$browser/scripts/build-android.sh"
  printf 'aapt2 build tool original\n' > "$aapt2"
  test -f "$default_out/obj/old-intermediate.dex"
  mkdir "$CHROMIUM_ROOT/.aegis-ci-lock"
  expect_failure "候选 CI 持锁时仍进入本地构建" "Another Chromium build holds" \
    bash "$browser/scripts/build-android.sh"
  local linked_root="$fixture/chromium-link"
  mkdir "$linked_root"
  cp "$CHROMIUM_ROOT/.gclient" "$linked_root/.gclient"
  ln -s "$src" "$linked_root/src"
  expect_failure "经由符号链接的源码绕过候选 CI 的锁" "Another Chromium build holds" \
    env CHROMIUM_ROOT="$linked_root" bash "$browser/scripts/build-android.sh"
  [[ ! -e "$linked_root/.aegis-ci-lock" ]] || fail "构建在链接路径留下了锁"
  rmdir "$CHROMIUM_ROOT/.aegis-ci-lock"
  local cancel_fixture="$fixture/cancel"
  mkdir "$cancel_fixture"
  (
    env TEST_CANCEL_FIXTURE="$cancel_fixture" TEST_DEFAULT_APK=canceled \
      bash "$browser/scripts/build-android.sh" > "$cancel_fixture/build.log" 2>&1 &
    build_pid=$!
    trap 'touch "$cancel_fixture/release"; wait "$build_pid" 2>/dev/null || true' EXIT
    for ((attempt = 0; attempt < 200; attempt++)); do
      [[ ! -e "$cancel_fixture/started" ]] || break
      kill -0 "$build_pid" 2>/dev/null || fail "取消测试中 Ninja 未启动"
      sleep 0.05
    done
    [[ -e "$cancel_fixture/started" ]] || fail "取消测试等待 Ninja 超时"
    kill -TERM "$build_pid"
    for ((attempt = 0; attempt < 160; attempt++)); do
      [[ ! -e "$cancel_fixture/signal" ]] || break
      sleep 0.05
    done
    [[ -e "$cancel_fixture/signal" ]] || fail "取消信号未转发到 Ninja"
    [[ -d "$CHROMIUM_ROOT/.aegis-ci-lock" && ! -e "$cancel_fixture/finished" ]] || \
      fail "Ninja 尚在工作时共享锁已释放"
    expect_failure "取消过程中并发构建取得了共享锁" "Another Chromium build holds" \
      bash "$browser/scripts/build-android.sh"
    touch "$cancel_fixture/release"
    cancel_status=0
    wait "$build_pid" || cancel_status=$?
    [[ "$cancel_status" == 143 && -e "$cancel_fixture/finished" ]] || fail "取消未等到 Ninja 退出"
    [[ ! -e "$CHROMIUM_ROOT/.aegis-ci-lock" ]] || fail "取消后共享锁未释放"
  )
  cmp "$default_out/.aegis-default-apk.json" "$fixture/default-receipt.json"
  cmp "$default_out/apks/ChromePublic.apk" "$fixture/dist/GCSA-aegis.apk"
  printf '\n# uncommitted driver change\n' >> "$browser/scripts/build-android.sh"
  expect_failure "未提交的构建脚本仍生成回执" "require a clean product checkout" \
    bash "$browser/scripts/build-android.sh"
  git -C "$fixture/product" restore -- apps/browser/scripts/build-android.sh
  cmp "$default_out/.aegis-default-apk.json" "$fixture/default-receipt.json"
  cmp "$default_out/apks/ChromePublic.apk" "$fixture/dist/GCSA-aegis.apk"

  local chromium_dep="$src/third_party/fixture-dependency"
  printf 'untracked sibling source\n' > "$src/third_party/gperf/untracked-source.cc"
  expect_failure "gperf Gitlink 的 CIPD 例外扩展到旁路源码" "populated without a Git checkout" \
    bash "$browser/scripts/build-android.sh"
  unlink "$src/third_party/gperf/untracked-source.cc"
  git -C "$fixture/product" update-index --assume-unchanged apps/browser/scripts/build-android.sh
  expect_failure "产品依赖被索引隐藏后仍签发回执" "Android product source has an index-hidden path" \
    bash "$browser/scripts/build-android.sh"
  git -C "$fixture/product" update-index --no-assume-unchanged apps/browser/scripts/build-android.sh
  printf 'unexpected dependency inputs\n' >> "$src/DEPS"
  expect_failure "额外修改的 ARM64 DEPS 被接受" "tracked build input hidden by an index flag differs" \
    bash "$browser/scripts/build-android.sh"
  printf 'infra/3pp/tools/gperf/linux-amd64\n' > "$src/DEPS"
  git -C "$chromium_dep" update-index --assume-unchanged header.h
  printf 'changed and hidden\n' > "$chromium_dep/header.h"
  expect_failure "被依赖索引隐藏的文件修改被接受" "tracked build input hidden by an index flag differs" \
    bash "$browser/scripts/build-android.sh"
  git -C "$chromium_dep" update-index --no-assume-unchanged header.h
  git -C "$chromium_dep" restore -- header.h
  git -C "$chromium_dep" update-index --assume-unchanged header.h
  chmod u+x "$chromium_dep/header.h"
  expect_failure "被依赖索引隐藏的执行权限变化被接受" "different executable mode" \
    bash "$browser/scripts/build-android.sh"
  chmod u-x "$chromium_dep/header.h"
  git -C "$chromium_dep" update-index --no-assume-unchanged header.h
  mv "$chromium_dep/.git" "$fixture/dependency.git"
  expect_failure "只有缓存文件的依赖被当成受钉扎的 Git checkout" "populated without a Git checkout" \
    bash "$browser/scripts/build-android.sh"
  mv "$fixture/dependency.git" "$chromium_dep/.git"
  git -C "$chromium_dep" commit --allow-empty -qm 'Wrong Chromium dependency revision'
  expect_failure "Chromium Git 依赖版本不符仍开始构建" "Git dependencies differ from the pinned checkout" \
    bash "$browser/scripts/build-android.sh"
  git -C "$chromium_dep" checkout -q --detach HEAD^
  git -C "$src" update-index --assume-unchanged third_party/fixture-dependency
  printf 'locally altered\n' > "$chromium_dep/header.h"
  expect_failure "父索引隐藏了依赖中的已修改文件" "Git dependencies differ from the pinned checkout" \
    bash "$browser/scripts/build-android.sh"
  git -C "$chromium_dep" restore -- header.h
  git -C "$src" update-index --no-assume-unchanged third_party/fixture-dependency
  expect_failure "构建中切换 V8 Git 依赖仍签发回执" "Git dependencies differ from the pinned checkout" \
    env TEST_DEFAULT_APK=unexpected TEST_CHANGED_DEPENDENCY=1 bash "$browser/scripts/build-android.sh"
  git -C "$src/v8/fixture-dependency" checkout -q --detach HEAD^
  expect_failure "构建中移除依赖仍签发回执" "changed during compilation" \
    env TEST_DEFAULT_APK=unexpected TEST_DEPENDENCY_QUARANTINE="$fixture/moved-v8-dependency" \
      bash "$browser/scripts/build-android.sh"
  mv "$fixture/moved-v8-dependency" "$src/v8/fixture-dependency"
  mv "$chromium_dep" "$fixture/moved-chromium-dependency"
  expect_failure "打包时依赖集合与 APK 回执不一致" "receipt does not match the staged APK or its source" \
    env DIST_DIR="$fixture/dependency-drift-dist" bash "$browser/scripts/package-android.sh"
  mv "$fixture/moved-chromium-dependency" "$chromium_dep"
  cmp "$default_out/.aegis-default-apk.json" "$fixture/default-receipt.json"
  cmp "$default_out/apks/ChromePublic.apk" "$fixture/dist/GCSA-aegis.apk"
  grep -Fxq 'default APK signature' "$default_out/apks/ChromePublic.apk.idsig"

  expect_failure "输入在构建中变化仍发布 APK" "build inputs changed during compilation" \
    env TEST_DEFAULT_APK=unexpected TEST_CHANGED_INPUTS=1 bash "$browser/scripts/build-android.sh"
  cmp "$default_out/.aegis-default-apk.json" "$fixture/default-receipt.json"
  cmp "$default_out/apks/ChromePublic.apk" "$fixture/dist/GCSA-aegis.apk"
  cp "$fixture/default-args.gn" "$default_out/args.gn"
  expect_failure "无法写入回执时仍发布 APK" "simulated receipt write failure" \
    env TEST_DEFAULT_APK=unexpected TEST_FAIL_RECEIPT=1 bash "$browser/scripts/build-android.sh"
  cmp "$default_out/.aegis-default-apk.json" "$fixture/default-receipt.json"
  cmp "$default_out/apks/ChromePublic.apk" "$fixture/dist/GCSA-aegis.apk"
  grep -Fxq 'default APK signature' "$default_out/apks/ChromePublic.apk.idsig"
  [[ ! -e "$CHROMIUM_ROOT/.aegis-ci-lock" ]] || fail "重建失败残留了 APK 构建锁"

  bash "$browser/scripts/build-android.sh" --internal-access-options alpha >/dev/null
  local internal_out="$src/out/AegisAndroidInternalAlpha"
  test -f "$internal_out/apks/AegisAccessOptionsTest.apk"
  expect_failure "专用测试 APK 缺失时仍报告成功" "Missing real APK from the Android internal-alpha build" \
    env TEST_MISSING_INSTRUMENTATION=1 bash "$browser/scripts/build-android.sh" --internal-access-options alpha
  [[ "$(cat "$internal_out/apks/AegisAccessOptionsTest.apk")" == "instrumentation APK" ]] || \
    fail "内部 APK 构建失败没有还原专用测试 APK"
  grep -Fxq 'instrumentation signature' "$internal_out/apks/AegisAccessOptionsTest.apk.idsig"
  cp "$src/out/AegisAndroidInternalAlpha/apks/ChromePublic.apk" "$src/out/AegisAndroid/apks/ChromePublic.apk"
  expect_failure "标准目录中缓存的内部 APK 被接受" "receipt does not match the staged APK" \
    env DIST_DIR="$fixture/swapped-apk-dist" bash "$browser/scripts/package-android.sh"
  [[ ! -e "$fixture/swapped-apk-dist" ]] || fail "缓存 APK 负例生成了侧载包"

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

  TEST_HOST_ARCH=x86_64 bash "$browser/scripts/build-android.sh" >/dev/null
  test ! -e "$default_out/obj/old-intermediate.dex"
  [[ -n "$(find "$src/out" -path '*/previous/obj/old-intermediate.dex' -print -quit)" ]] || \
    fail "旧编译产物没有保留在归档目录"
  if grep -Fq 'host_cpu =' "$src/out/AegisAndroid/args.gn"; then
    fail "原生 x64 构建写入了模拟宿主参数"
  fi
  DIST_DIR="$fixture/native-dist" bash "$browser/scripts/package-android.sh" >/dev/null
  cmp "$src/out/AegisAndroid/apks/ChromePublic.apk" "$fixture/native-dist/GCSA-aegis.apk"
)

check_arm64_build_and_package
printf 'PASS: Android package path and publish guards\n'
