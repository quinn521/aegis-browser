#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BROWSER_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
TEST_ROOT="$(mktemp -d "${TMPDIR:-/tmp}/aegis-android-build-profile.XXXXXX")"
trap 'rm -rf "$TEST_ROOT"' EXIT

# shellcheck source=android-build-profile.sh
source "$SCRIPT_DIR/android-build-profile.sh"

fail() {
  printf 'FAIL: %s\n' "$1" >&2
  exit 1
}

has_line() {
  grep -qx "$2" <<< "$1"
}

count_matches() {
  grep -c "$2" <<< "$1" || true
}

assert_assignment() {
  local tokens
  tokens="$(aegis_android_gn_scan "" <<< "$1")"
  awk -v name="$2" -v value="$3" '
    prior_name == name && prior == "=" && $0 == value { found++ }
    { prior_name = prior; prior = $0 }
    END { exit found != 1 }
  ' <<< "$tokens" || fail "GN 参数缺少唯一赋值：$2 = $3"
}

product_args="$BROWSER_DIR/args/aegis-android.gn"
production_default="$(aegis_android_gn_args "$product_args" default)"
[[ "$production_default" == "$(cat "$product_args")" ]] || fail "default 配置改动了产品模板"
assert_assignment "$production_default" android_channel '"dev"'
assert_assignment "$production_default" aegis_android_access_product_channel '"debug"'
assert_assignment "$production_default" chrome_public_manifest_package '"com.gcsa.aegis"'
assert_assignment "$production_default" target_cpu '"arm64"'
production_alpha="$(aegis_android_gn_args "$product_args" internal-alpha)"
assert_assignment "$production_alpha" android_channel '"canary"'
assert_assignment "$production_alpha" aegis_android_access_product_channel '"alpha"'

ARGS_FILE="$TEST_ROOT/base.gn"
printf '%s\n' 'android_channel = "default"' 'chrome_public_manifest_package = "com.gcsa.aegis"' \
  'target_cpu = "arm64"' 'android_override_version_name = "Ver 7.5 (345)"' \
  'android_override_version_code = "2007000345"' > "$ARGS_FILE"

default_args="$(aegis_android_gn_args "$ARGS_FILE" default)"
[[ "$default_args" == "$(cat "$ARGS_FILE")" ]] || fail "default 配置改动了基础参数"
has_line "$default_args" 'android_channel = "default"' || fail "default 配置改动了渠道"

commented_base="$TEST_ROOT/commented.gn"
{
  sed 's/^android_channel = "default"$/&  # aegis_android_access_product_channel = "debug"/' \
    "$ARGS_FILE"
  printf '%s\n' \
    '  # aegis_android_internal_access_options = true' \
    'assert(true, "escaped quote: \" and hash: #") # aegis_android_access_product_channel' \
    'assert(true, "aegis_android_internal_access_options and aegis_android_access_product_channel")'
} > "$commented_base"
default_with_comments="$(aegis_android_gn_args "$commented_base" default)" ||
  fail "default 配置拒绝了只在注释或字符串里出现的内部参数"
[[ "$default_with_comments" == "$(cat "$commented_base")" ]] ||
  fail "default 配置改动了含注释的基础参数"
for profile in alpha debug; do
  case "$profile" in
    alpha) channel=canary ;;
    debug) channel=dev ;;
  esac
  internal_with_comments="$(aegis_android_gn_args "$commented_base" "internal-$profile")" ||
    fail "$profile 配置拒绝了只在注释或字符串里出现的内部参数"
  grep -Fxq "android_channel = \"$channel\"  # aegis_android_access_product_channel = \"debug\"" \
    <<< "$internal_with_comments" || fail "$profile 未改写频道或保留行末注释"
  grep -Fxq "aegis_android_access_product_channel = \"$profile\"" \
    <<< "$internal_with_comments" || fail "$profile 未设置实际产品渠道"
done

spaced_base="$TEST_ROOT/spaced.gn"
sed -e 's/^android_channel = /  android_channel=/' \
  -e 's/^chrome_public_manifest_package = / chrome_public_manifest_package=/' \
  "$commented_base" > "$spaced_base"
spaced_internal="$(aegis_android_gn_args "$spaced_base" internal-alpha)" ||
  fail "合法的 GN 缩进或等号间距导致内部 Alpha 配置失败"
grep -Fxq '  android_channel="canary"  # aegis_android_access_product_channel = "debug"' \
  <<< "$spaced_internal" || fail "内部配置改动了渠道的缩进、等号间距或注释"
grep -Fxq ' chrome_public_manifest_package="com.gcsa.aegis"' \
  <<< "$spaced_internal" || fail "内部配置改动了包名排版"

wrapped_base="$TEST_ROOT/wrapped.gn"
sed -e 's/^android_channel = /android_channel =\
# channel comment\
  /' \
  -e 's/^chrome_public_manifest_package = /chrome_public_manifest_package =\
    /' "$commented_base" > "$wrapped_base"
wrapped_internal="$(aegis_android_gn_args "$wrapped_base" internal-debug)" ||
  fail "合法的跨行 GN 赋值导致内部 Debug 配置失败"
expected_wrapped="$(
  sed 's/^  "default"/  "dev"/' "$wrapped_base"
  printf '%s\n' 'aegis_android_access_product_channel = "debug"' \
    'aegis_android_internal_access_options = true'
)"
[[ "$wrapped_internal" == "$expected_wrapped" ]] ||
  fail "改写跨行赋值时修改了渠道值之外的基础参数"

check_internal() {
  local profile="$1" channel="$2" product="$3" args
  args="$(aegis_android_gn_args "$ARGS_FILE" "internal-$profile")"
  has_line "$args" "android_channel = \"$channel\"" || fail "$profile 未使用 $channel 渠道"
  [[ "$(count_matches "$args" '^android_channel =')" == 1 ]] || fail "$profile 渠道不唯一"
  has_line "$args" "aegis_android_access_product_channel = \"$product\"" || \
    fail "$profile 未声明 $product 产品渠道"
  has_line "$args" 'aegis_android_internal_access_options = true' || fail "$profile 未显式开启"
  has_line "$args" 'chrome_public_manifest_package = "com.gcsa.aegis"' || fail "$profile 改变了包名"
  [[ "$(count_matches "$args" '^chrome_public_manifest_package =')" == 1 ]] || \
    fail "$profile 包名不唯一"
  has_line "$args" 'target_cpu = "arm64"' || fail "$profile 改变了目标架构"
}
check_internal alpha canary alpha
check_internal debug dev debug
[[ "$(aegis_android_internal_out_name alpha)" == AegisAndroidInternalAlpha ]] || fail "alpha 输出目录"
[[ "$(aegis_android_internal_out_name debug)" == AegisAndroidInternalDebug ]] || fail "debug 输出目录"

expect_profile_failure() {
  local label="$1" file="$2" profile="$3"
  if aegis_android_gn_args "$file" "$profile" > /dev/null 2>&1; then
    fail "$label"
  fi
}
expect_profile_failure "接受了 beta 内部配置" "$ARGS_FILE" internal-beta
expect_profile_failure "接受了 release 内部配置" "$ARGS_FILE" internal-release
aegis_android_internal_out_name release > /dev/null 2>&1 && fail "release 有内部输出目录"

enabled_base="$TEST_ROOT/enabled.gn"
{ cat "$ARGS_FILE"; echo 'aegis_android_internal_access_options = true'; } > "$enabled_base"
expect_profile_failure "基础参数已开启时仍生成 default" "$enabled_base" default
expect_profile_failure "基础参数已开启时仍生成内部配置" "$enabled_base" internal-alpha

nested_base="$TEST_ROOT/nested.gn"
{
  cat "$commented_base"
  printf '%s\n' 'if ("\"#tag" == "\"#tag") { aegis_android_access_product_channel = "alpha" } # valid comment'
} > "$nested_base"
expect_profile_failure "接受了含引号和井号的块内渠道设置" "$nested_base" default
expect_profile_failure "接受了含引号和井号的块内渠道设置" "$nested_base" internal-debug
expect_profile_failure "接受了缺失的基础参数文件" "$TEST_ROOT/missing.gn" default

check_default_build_rejects_enabled_args() {
  local output
  if output="$(CHROMIUM_ROOT="$fixture_chromium" bash "$fixture/scripts/build-android.sh" "$@" 2>&1)"; then
    fail "build-android.sh 接受了开启内部功能的基础参数"
  fi
  [[ "$output" == *"Android 基础参数不得开启内部 Access Options。"* ]] ||
    fail "普通构建没有在 profile 校验处失败：$output"
}

fixture_product="$TEST_ROOT/product"
fixture="$fixture_product/apps/browser"
fixture_chromium="$TEST_ROOT/chromium"
fixture_out="$fixture_chromium/src/out/AegisAndroid"
mkdir -p "$fixture/scripts/ci" "$fixture/args" "$fixture_out"
cp "$SCRIPT_DIR/"{build-android.sh,android-build-profile.sh,android_version.py,build_processes.py,common.sh,macos_sparkle.py,release-contract.py,verify-build-source.py} "$fixture/scripts/"
cp "$SCRIPT_DIR/ci/"{android_apk.py,android_build_snapshot.py,android_cipd.py,candidate.py} "$fixture/scripts/ci/"
printf '%s\n' 'touch "$2/core-built"' > "$fixture/scripts/build-android-access-core.sh"
printf '%s\n' 'exit 0' > "$fixture/scripts/build-android-torrent.sh"
printf '%s\n' 'import sys; sys.exit(0)' > "$fixture/scripts/verify-file-viewer-resources.py"
git -C "$fixture_product" init -q
git -C "$fixture_product" config user.name 'Aegis fixture'
git -C "$fixture_product" config user.email 'fixture@example.invalid'
git -C "$fixture_product" config commit.gpgsign false
commit_profile_fixture() {
  git -C "$fixture_product" add apps/browser
  if ! git -C "$fixture_product" diff --cached --quiet; then
    git -C "$fixture_product" commit -qm 'Profile input fixture'
  fi
}
cp "$enabled_base" "$fixture/args/aegis-android.gn"
commit_profile_fixture
check_default_build_rejects_enabled_args
check_default_build_rejects_enabled_args --app-bundle alpha
check_default_build_rejects_enabled_args --app-bundle release
cp "$enabled_base" "$fixture_out/args.gn"
touch "$fixture_out/build.ninja"
check_default_build_rejects_enabled_args

(
  export CHROMIUM_ROOT="$fixture_chromium"
  export DEPOT_TOOLS_DIR="$fixture/no-depot-tools"
  export AEGIS_ANDROID_MIN_FREE_GB=0
  unset OUT_DIR AEGIS_TEST_UNAME_MACHINE AEGIS_ANDROID_ALLOW_ARM64_HOST AEGIS_ANDROID_EXPERIMENTAL_ARM64
  cp "$BROWSER_DIR/CHROMIUM_VERSION" "$fixture/"
  printf 'target_os = ["android"]\n' > "$CHROMIUM_ROOT/.gclient"
  touch "$CHROMIUM_ROOT/.aegis-cipd.lock"
  mkdir -p "$CHROMIUM_ROOT/src/v8"
  for repo in "$CHROMIUM_ROOT/src" "$CHROMIUM_ROOT/src/v8"; do
    git -C "$repo" init -q
    git -C "$repo" config user.name 'Aegis fixture'
    git -C "$repo" config user.email 'fixture@example.invalid'
    git -C "$repo" config commit.gpgsign false
    git -C "$repo" commit --allow-empty -qm 'Fixture base'
  done
  chmod 0755 "$CHROMIUM_ROOT" "$CHROMIUM_ROOT/src" "$CHROMIUM_ROOT/src/out" "$CHROMIUM_ROOT/src/v8"
  chmod 0644 "$CHROMIUM_ROOT/.aegis-cipd.lock"
  { cat "$commented_base"; echo 'import("//internal.gni")'; } > "$fixture/args/aegis-android.gn"
  cp "$fixture/args/aegis-android.gn" "$fixture_out/args.gn"

  uname() {
    case "$1" in
      -s) printf '%s\n' Linux ;;
      -m) printf '%s\n' "${AEGIS_TEST_UNAME_MACHINE:-x86_64}" ;;
      *) return 1 ;;
    esac
  }
  python3() {
    if [[ "$1" == */verify-build-source.py ]]; then
      command python3 -c 'import os; os.fstat(8)'
      printf '{"chromiumBase":"%040d","patchDirectory":"patches-android","sourceHead":"%040d","chromiumTree":"%040d","v8Tree":"%040d"}\n' 1 2 3 4
      return
    fi
    command python3 "$@"
  }
  format_fixture_gn() {
    # Model GN moving these independent, adjacent imports into canonical order.
    awk '
      /^import\("\/\/a\.gni"\)$/ { first = $0; next }
      /^import\("\/\/z\.gni"\)$/ { last = $0; next }
      { print }
      END {
        if (first != "") print first
        if (last != "") print last
      }
    '
  }
  gn_fixture_arg() {
    printf '{"name":"%s","default":{"value":"%s"}}' "$1" "$2"
  }
  gn() {
    case "$1" in
      format)
        [[ "$2" == --stdin ]] || return 1
        format_fixture_gn
        ;;
      gen)
        mkdir -p "$2"
        format_fixture_gn <<< "${3#--args=}" > "$2/args.gn"
        printf '%s\n' generated-profile > "$2/build.ninja"
        ;;
      args)
        [[ "$3" == --list && "$4" == --short && "$5" == --json ]] || return 1
        local enabled=false product='\"debug\"' channel='\"dev\"' package='\"com.gcsa.aegis\"'
        if grep -Fxq 'import("//internal.gni")' "$2/args.gn"; then
          enabled=true product='\"alpha\"'
        elif grep -Fxq 'aegis_android_internal_access_options = true' "$2/args.gn"; then
          enabled=true product='\"alpha\"' channel='\"canary\"'
        fi
        if grep -Fxq 'chrome_public_manifest_package += ".internal"' "$2/args.gn"; then
          package='\"com.gcsa.aegis.internal\"'
        fi
        if [[ "${GN_PROFILE_WRONG_CHANNEL:-}" == 1 ]]; then
          channel='\"stable\"'
        fi
        if [[ "${GN_PROFILE_DIAGNOSTICS:-}" == 1 && "${6:-}" != -q ]]; then
          printf '%s\n' 'aegis_android_internal_access_options = false' \
            'aegis_android_access_product_channel = "unknown"'
        fi
        if [[ "${GN_PROFILE_MALFORMED:-}" == 1 ]]; then
          printf '%s\n' 'unexpected non-JSON output'
        fi
        printf '['
        if [[ "${GN_PROFILE_DUPLICATE:-}" == 1 ]]; then
          gn_fixture_arg aegis_android_internal_access_options false
          printf ','
        fi
        gn_fixture_arg aegis_android_internal_access_options "$enabled"
        printf ','
        gn_fixture_arg aegis_android_access_product_channel "$product"
        printf ','
        gn_fixture_arg android_channel "$channel"
        printf ','
        gn_fixture_arg chrome_public_manifest_package "$package"
        printf ','
        gn_fixture_arg host_cpu '\"x64\"'
        printf ','
        gn_fixture_arg target_os '\"android\"'
        printf ','
        gn_fixture_arg target_cpu "\\\"${GN_PROFILE_TARGET_CPU:-arm64}\\\""
        printf ']\n'
        ;;
      *) return 1 ;;
    esac
  }
  autoninja() {
    [[ "$1" == -C ]] || return 1
    [[ -f "$2/core-built" ]] || return 1
    touch "$CHROMIUM_ROOT/ninja-invoked"
    cp "$2/build.ninja" "$CHROMIUM_ROOT/ninja-graph"
    cp "$2/args.gn" "$CHROMIUM_ROOT/ninja-args"
    printf '%s\n' "${@:3}" > "$CHROMIUM_ROOT/ninja-targets"
    return 1
  }
  # This fixture exercises profile admission. The package guard runs the full identity.
  node() { [[ "$2" == --verify-android-drivers || ( "$2" == --phase && "$3" == begin ) ]]; }
  export -f uname python3 format_fixture_gn gn_fixture_arg gn autoninja node
  mkdir -p "$CHROMIUM_ROOT/src/buildtools/linux64" "$CHROMIUM_ROOT/src/third_party/ninja" "$DEPOT_TOOLS_DIR"
  printf '%s\n' '#!/usr/bin/env bash' 'gn "$@"' > "$CHROMIUM_ROOT/src/buildtools/linux64/gn"
  printf '%s\n' '#!/usr/bin/env bash' 'autoninja "$@"' > "$CHROMIUM_ROOT/src/third_party/ninja/ninja"
  printf '%s\n' '#!/usr/bin/env bash' 'autoninja "$@"' > "$DEPOT_TOOLS_DIR/autoninja"
  chmod +x "$CHROMIUM_ROOT/src/buildtools/linux64/gn" "$CHROMIUM_ROOT/src/third_party/ninja/ninja" "$DEPOT_TOOLS_DIR/autoninja"

  run_profile_build() {
    local archive
    for archive in "$fixture_out"/.aegis/previous-build.* \
      "$CHROMIUM_ROOT/src/out/AegisAndroidInternalAlpha"/.aegis/previous-build.*; do
      if [[ -d "$archive" ]]; then mv "$archive" "$(mktemp -d "$TEST_ROOT/retired.XXXXXX")/"; fi
    done
    bash "$fixture/scripts/build-android.sh" "$@"
  }

  check_build_rejects_args() {
    local expected="$1" output
    shift
    commit_profile_fixture
    if output="$(run_profile_build "$@" 2>&1)"; then
      fail "build-android.sh 接受了不合规的 GN 参数"
    fi
    [[ "$output" == *"$expected"* ]] ||
      fail "GN 参数校验应报告 $expected，实际输出：$output"
    [[ ! -e "$CHROMIUM_ROOT/ninja-invoked" ]] || fail "参数不合规时调用了 autoninja"
  }

  clean_out="$CHROMIUM_ROOT/src/out/no-import"
  mkdir "$clean_out"
  cp "$ARGS_FILE" "$clean_out/args.gn"
  GN_PROFILE_DIAGNOSTICS=1 aegis_android_verify_gn_args "$clean_out" default
  aegis_android_gn_args "$ARGS_FILE" internal-alpha > "$clean_out/args.gn"
  aegis_android_verify_gn_args "$clean_out" internal-alpha
  default_error='生效 GN 参数必须包含：aegis_android_internal_access_options = false'
  AEGIS_TEST_UNAME_MACHINE=aarch64 AEGIS_ANDROID_EXPERIMENTAL_ARM64=true \
    check_build_rejects_args 'AEGIS_ANDROID_ALLOW_ARM64_HOST=1'
  AEGIS_TEST_UNAME_MACHINE=armv7l AEGIS_ANDROID_ALLOW_ARM64_HOST=1 \
    check_build_rejects_args 'require Linux ARM64 with QEMU or native x86-64 Linux'
  check_build_rejects_args "$default_error"
  rm "$fixture_out/build.ninja"
  check_build_rejects_args "$default_error"
  AEGIS_TEST_UNAME_MACHINE=aarch64 AEGIS_ANDROID_EXPERIMENTAL_ARM64=true \
    AEGIS_ANDROID_VERSION_NAME=0.8.0 AEGIS_ANDROID_VERSION_CODE=1 \
    GITHUB_RUN_ID=42 GITHUB_RUN_ATTEMPT=1 GITHUB_SHA="$(git -C "$fixture_product" rev-parse HEAD)" \
    OUT_DIR="$CHROMIUM_ROOT/src/out/AegisAndroidDelivery-42-1" \
    check_build_rejects_args "$default_error" --app-bundle alpha
  bundle_args="$CHROMIUM_ROOT/src/out/AegisAndroidDelivery-42-1/args.gn"
  grep -Fxq 'host_cpu = "x64"' "$bundle_args" || fail "ARM64 AAB 未设置 x64 宿主工具链"
  grep -Fxq 'android_override_version_name = "0.8.0"' "$bundle_args" || fail "AAB 未使用提交的版本名"
  grep -Fxq 'android_override_version_code = "1"' "$bundle_args" || fail "AAB 未使用提交的版本号"
  GN_PROFILE_DIAGNOSTICS=1 check_build_rejects_args "$default_error"
  GN_PROFILE_MALFORMED=1 check_build_rejects_args '生效 GN 参数的 JSON 输出无效'
  GN_PROFILE_DUPLICATE=1 check_build_rejects_args '生效 GN 参数的 JSON 输出无效'

  { cat "$ARGS_FILE"; echo 'chrome_public_manifest_package += ".internal"'; } > "$fixture/args/aegis-android.gn"
  package_error='生效 GN 参数必须包含：chrome_public_manifest_package = "com.gcsa.aegis"'
  rm -f "$fixture_out/build.ninja"
  check_build_rejects_args "$package_error"
  check_build_rejects_args "$package_error" --internal-access-options alpha
  check_build_rejects_args "$package_error" --internal-access-options alpha
  cp "$ARGS_FILE" "$fixture/args/aegis-android.gn"
  rm -f "$fixture_out/build.ninja"
  GN_PROFILE_WRONG_CHANNEL=1 check_build_rejects_args '生效 GN 参数必须包含：android_channel = "dev"'
  GN_PROFILE_TARGET_CPU=x64 check_build_rejects_args '生效 GN 参数必须包含：target_cpu = "arm64"'

  { cat "$ARGS_FILE"; printf '%s\n' 'android_override_version_name += " test version"'; } \
    > "$fixture/args/aegis-android.gn"
  internal_out="$CHROMIUM_ROOT/src/out/AegisAndroidInternalAlpha"
  mkdir -p "$internal_out"
  aegis_android_gn_args "$fixture/args/aegis-android.gn" internal-alpha |
    sed 's/" test version"/"testversion"/' > "$internal_out/args.gn"
  if aegis_android_gn_args_match <(aegis_android_gn_args "$fixture/args/aegis-android.gn" internal-alpha) \
      "$internal_out/args.gn"; then
    fail "内部参数比较忽略了引号内的空白"
  fi

  { cat "$ARGS_FILE"; printf '%s\n' 'android_override_version_name += " # expected"'; } \
    > "$fixture/args/aegis-android.gn"
  sed 's/ # expected"/ # stale"/' "$fixture/args/aegis-android.gn" > "$fixture_out/args.gn"
  if aegis_android_gn_args_match "$fixture/args/aegis-android.gn" "$fixture_out/args.gn"; then
    fail "默认参数比较忽略了引号内的井号"
  fi

  # Smuggle a stale graph behind equivalent arguments. A successful args query
  # describes the current profile, while Ninja must use a freshly generated graph.
  sed 's/^android_channel = "default"$/android_channel="default" # cached comment/' \
    "$fixture/args/aegis-android.gn" > "$fixture_out/args.gn"
  printf '%s\n' 'host_cpu = "x64"' >> "$fixture_out/args.gn"
  printf '%s\n' stale-internal-profile > "$fixture_out/build.ninja"
  commit_profile_fixture
  if AEGIS_TEST_UNAME_MACHINE=aarch64 AEGIS_ANDROID_ALLOW_ARM64_HOST=1 \
      run_profile_build > /dev/null 2>&1; then
    fail "模拟 autoninja 应以失败状态结束"
  fi
  [[ -e "$CHROMIUM_ROOT/ninja-invoked" ]] || fail "只改注释和排版时没有进入构建"
  grep -Fxq generated-profile "$CHROMIUM_ROOT/ninja-graph" || fail "普通 APK 使用了旧构建图"
  grep -Fxq 'host_cpu = "x64"' "$CHROMIUM_ROOT/ninja-args" || fail "ARM64 普通 APK 未设置 x64 宿主工具链"
  [[ "$(cat "$CHROMIUM_ROOT/ninja-targets")" == chrome_public_apk ]] || fail "ARM64 默认 APK 构建目标错误"

  rm "$CHROMIUM_ROOT/ninja-graph"
  aegis_android_gn_args "$fixture/args/aegis-android.gn" internal-alpha arm64 > "$internal_out/args.gn"
  printf '%s\n' stale-default-profile > "$internal_out/build.ninja"
  if AEGIS_TEST_UNAME_MACHINE=arm64 AEGIS_ANDROID_ALLOW_ARM64_HOST=1 \
      run_profile_build --internal-access-options alpha > /dev/null 2>&1; then
    fail "模拟 autoninja 应以失败状态结束"
  fi
  grep -Fxq generated-profile "$CHROMIUM_ROOT/ninja-graph" || fail "内部 APK 使用了旧构建图"
  grep -Fxq 'host_cpu = "x64"' "$CHROMIUM_ROOT/ninja-args" || fail "ARM64 内部 APK 未设置 x64 宿主工具链"
  [[ "$(cat "$CHROMIUM_ROOT/ninja-targets")" == $'chrome_public_apk\naegis_access_options_test_apk' ]] ||
    fail "ARM64 内部 Alpha 构建缺少产品 APK 或专用测试 APK"

  # Each attempt regenerates the canonical graph from the profile template.
  { cat "$ARGS_FILE"; printf '%s\n' 'import("//z.gni")' 'import("//a.gni")'; } > "$fixture/args/aegis-android.gn"
  format_fixture_gn < "$fixture/args/aegis-android.gn" > "$fixture_out/args.gn"
  commit_profile_fixture
  for attempt in 1 2; do
    rm "$CHROMIUM_ROOT/ninja-invoked"
    if run_profile_build > /dev/null 2>&1; then
      fail "模拟 autoninja 应以失败状态结束"
    fi
    [[ -e "$CHROMIUM_ROOT/ninja-invoked" ]] || fail "第 $attempt 次未生成规范化 GN 构建图"
  done
)

no_channel="$TEST_ROOT/no-channel.gn"
grep -v '^android_channel = ' "$ARGS_FILE" > "$no_channel"
expect_profile_failure "缺少 default 渠道时仍生成内部配置" "$no_channel" internal-alpha

two_channels="$TEST_ROOT/two-channels.gn"
{ cat "$ARGS_FILE"; echo 'android_channel = "stable"'; } > "$two_channels"
expect_profile_failure "重复渠道时仍生成内部配置" "$two_channels" internal-debug

other_package="$TEST_ROOT/other-package.gn"
sed 's/^chrome_public_manifest_package = .*/chrome_public_manifest_package = "org.chromium.chrome"/' \
  "$ARGS_FILE" > "$other_package"
expect_profile_failure "非产品包名时仍生成内部配置" "$other_package" internal-alpha

two_packages="$TEST_ROOT/two-packages.gn"
{ cat "$ARGS_FILE"; echo 'chrome_public_manifest_package = "org.chromium.chrome"'; } > "$two_packages"
expect_profile_failure "重复包名赋值时仍生成 alpha 内部配置" "$two_packages" internal-alpha
expect_profile_failure "重复包名赋值时仍生成 debug 内部配置" "$two_packages" internal-debug

# 入口只接受显式组合；宿主检查保持不变，任何宿主都不会在测试根目录留下输出。
for bad in "--internal-access-options beta" "--internal-access-options release" \
           "--internal-access-options" "--internal-access-options alpha --app-bundle alpha"; do
  # shellcheck disable=SC2086
  if output="$(CHROMIUM_ROOT="$TEST_ROOT/absent" bash "$SCRIPT_DIR/build-android.sh" $bad 2>&1)"; then
    fail "build-android.sh 接受了 $bad"
  fi
  [[ "$output" == *"Usage: build-android.sh"* ]] || fail "$bad 未在参数检查处失败：$output"
done
if CHROMIUM_ROOT="$TEST_ROOT/absent" bash "$SCRIPT_DIR/build-android.sh" \
    --internal-access-options alpha > /dev/null 2>&1; then
  fail "缺少源码时内部构建仍成功"
fi
[[ ! -e "$TEST_ROOT/absent" ]] || fail "内部构建在缺少源码时创建了目录"

printf 'PASS: Android build profiles keep Access Options internal-only\n'
