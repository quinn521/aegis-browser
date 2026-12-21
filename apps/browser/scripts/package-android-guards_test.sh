#!/usr/bin/env bash
set -euo pipefail

operation_umask="$(umask)"
umask 0022

# Keep historical fixture permissions stable while each command gets the test umask.
env() (
  umask "$operation_umask"
  command env "$@"
)

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TEST_ROOT="$(mktemp -d "${TMPDIR:-/tmp}/aegis-android-package-guards.XXXXXX")"
TEST_ROOT="$(cd "$TEST_ROOT" && pwd -P)"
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
if [[ -n "${EXPECTED_CHROMIUM_SRC:-}" ]]; then
  [[ "${CHROMIUM_SRC:-}" == "$EXPECTED_CHROMIUM_SRC" ]]
fi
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
expect_failure "接受了错误的 Android 产品版本" "与 Android 实际产品版本不一致" \
  env CHROMIUM_ROOT="$PACKAGE_ROOT" AEGIS_PACKAGE_VERSION=0.1.0 \
    DIST_DIR="$TEST_ROOT/version-dist" bash "$SCRIPT_DIR/package-android.sh"

expect_failure "未绑定站点的打包不应创建站点锁" "sync account provision" \
  env CHROMIUM_ROOT="$PACKAGE_ROOT" DIST_DIR="$TEST_ROOT/unprovisioned" bash "$SCRIPT_DIR/package-android.sh"
[[ ! -e "$PACKAGE_ROOT/.aegis-cipd.lock" && ! -e "$TEST_ROOT/unprovisioned" ]] || fail "只读打包写入了未配置的站点"
touch "$PACKAGE_ROOT/.aegis-cipd.lock"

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
    bash "$SCRIPT_DIR/package-android.sh" --legacy-unbound-apk
[[ -f "$FAIL_NODE" ]] || fail "identity 失败负例未到达 node"
[[ "$(find "$FAIL_DIST" -mindepth 1 -maxdepth 1 | wc -l | tr -d ' ')" == "1" ]] || \
  fail "identity 失败改变了 dist 文件集"
[[ "$(shasum -a 256 "$FAIL_SENTINEL" | awk '{print $1}')" == "$before_sha" ]] || \
  fail "identity 失败改变了 dist sentinel"
[[ ! -e "$FAIL_CASE/.aegis-android-package.lock" ]] || fail "identity 失败残留了 lock"
[[ -z "$(find "$FAIL_CASE" -maxdepth 1 -name '.aegis-android-package.*' -print -quit)" ]] || \
  fail "identity 失败残留了暂存目录"

PRIVATE_SITE="$TEST_ROOT/private-site"
PRIVATE_STORAGE="$TEST_ROOT/private storage [*]"
PRIVATE_JOB="$PRIVATE_STORAGE/android-build-fixture"
mkdir -p "$PRIVATE_SITE/src" "$PRIVATE_SITE/.aegis-producer-site-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa" "$PRIVATE_JOB/src/out/AegisAndroid/apks"
chmod 700 "$PRIVATE_STORAGE" "$PRIVATE_JOB"
chmod 700 "$PRIVATE_SITE"/.aegis-producer-site-*
touch "$PRIVATE_SITE/.aegis-cipd.lock"
printf 'private-apk\n' > "$PRIVATE_JOB/src/out/AegisAndroid/apks/ChromePublic.apk"
python3 - "$SCRIPT_DIR/ci" "$PRIVATE_SITE" "$PRIVATE_JOB" <<'PY'
from pathlib import Path
import sys
sys.path.insert(0, sys.argv[1])
from android_build_snapshot import record_snapshot
site, job = map(Path, sys.argv[2:])
record_snapshot(site, site / 'src/out/AegisAndroid', job, {'sourceVerified': True})
PY
mkdir -p "$PRIVATE_SITE/src/out/AegisAndroid/apks"
printf 'stale-public-apk\n' > "$PRIVATE_SITE/src/out/AegisAndroid/apks/ChromePublic.apk"
expect_failure 'Private provenance accepted stale public APK without its private root' \
  'Restore AEGIS_ANDROID_PRIVATE_BUILD_ROOT' \
  env -u AEGIS_ANDROID_PRIVATE_BUILD_ROOT PATH="$FAKE_BIN:$PATH" CHROMIUM_ROOT="$PRIVATE_SITE" \
    DIST_DIR="$TEST_ROOT/private-dist" FAKE_NODE_REACHED="$TEST_ROOT/private-node" \
    FAKE_NODE_MODE=success bash "$SCRIPT_DIR/package-android.sh"
[[ ! -e "$TEST_ROOT/private-dist" && ! -e "$TEST_ROOT/private-node" ]] || fail 'Private fallback mutated dist or reached identity'
mkdir -m 700 "$TEST_ROOT/wrong-private-storage"
expect_failure 'Private provenance accepted a different root' \
  'Restore the original AEGIS_ANDROID_PRIVATE_BUILD_ROOT' \
  env CHROMIUM_ROOT="$PRIVATE_SITE" AEGIS_ANDROID_PRIVATE_BUILD_ROOT="$TEST_ROOT/wrong-private-storage" \
    DIST_DIR="$TEST_ROOT/private-dist" bash "$SCRIPT_DIR/package-android.sh"
mv "$PRIVATE_JOB" "$PRIVATE_STORAGE/saved-job"
expect_failure 'Private provenance accepted a missing retained job' 'android-build-fixture' \
  env CHROMIUM_ROOT="$PRIVATE_SITE" AEGIS_ANDROID_PRIVATE_BUILD_ROOT="$PRIVATE_STORAGE" \
    DIST_DIR="$TEST_ROOT/private-dist" bash "$SCRIPT_DIR/package-android.sh"
mv "$PRIVATE_STORAGE/saved-job" "$PRIVATE_JOB"
python3 - "$SCRIPT_DIR/ci" "$PRIVATE_SITE" "$PRIVATE_STORAGE" <<'PY'
import json
from pathlib import Path
import sys
sys.path.insert(0, sys.argv[1])
from android_build_snapshot import registry_path
site, storage = map(Path, sys.argv[2:])
path = registry_path(site, site / 'src/out/AegisAndroid', storage)
record = json.loads(path.read_bytes())
record['jobName'] = 'android-build-other'
path.write_text(json.dumps(record))
PY
expect_failure 'Private provenance accepted a mismatched retained job' 'retained job provenance' \
  env CHROMIUM_ROOT="$PRIVATE_SITE" AEGIS_ANDROID_PRIVATE_BUILD_ROOT="$PRIVATE_STORAGE" \
    DIST_DIR="$TEST_ROOT/private-dist" bash "$SCRIPT_DIR/package-android.sh"
[[ ! -e "$TEST_ROOT/private-dist" && ! -e "$TEST_ROOT/private-node" ]] || fail 'Invalid private job mutated dist'
python3 - "$SCRIPT_DIR/ci" "$PRIVATE_SITE" "$PRIVATE_JOB" <<'PY'
from pathlib import Path
import sys
sys.path.insert(0, sys.argv[1])
from android_build_snapshot import registry_path
site, job = map(Path, sys.argv[2:])
path = registry_path(site, site / 'src/out/AegisAndroid', job.parent)
# Recover after intent publication and before a matching private registry.
path.unlink()
PY
# Both selectors must reach the real identity CLI after locating the retained
# job. This single-account fixture cannot authenticate a private APK.
mv "$PRIVATE_SITE/src" "$PRIVATE_SITE/src.next"
mkdir -p "$PRIVATE_SITE/src/out" "$PRIVATE_SITE/src.next/out/nested"
PRIVATE_ALIAS="$TEST_ROOT/private-site-alias"
ln -s "$PRIVATE_SITE" "$PRIVATE_ALIAS"
printf '{"sourceRoot":"%s/src"}\n' "$PRIVATE_SITE" > "$TEST_ROOT/retained-runner.json"
for selected in "$PRIVATE_SITE/src" "$PRIVATE_ALIAS/src.next"; do
  expect_failure 'Private packaging did not reach the real identity gate' 'private Android identity failed' \
    env CHROMIUM_ROOT="$PRIVATE_SITE" CHROMIUM_SRC="$selected" OUT_DIR="$selected/out/./AegisAndroid" \
      AEGIS_ANDROID_PRIVATE_BUILD_ROOT="$PRIVATE_STORAGE" DIST_DIR="$TEST_ROOT/private-dist" \
      bash "$SCRIPT_DIR/package-android.sh"
done
expect_failure 'Configured rotated package bypassed the retained private identity gate' 'private Android identity failed' \
  env AEGIS_CI_CONFIG="$TEST_ROOT/retained-runner.json" CHROMIUM_ROOT="$PRIVATE_SITE" CHROMIUM_SRC="$PRIVATE_ALIAS/src.next" \
    AEGIS_ANDROID_PRIVATE_BUILD_ROOT="$PRIVATE_STORAGE" DIST_DIR="$TEST_ROOT/private-dist" \
    bash "$SCRIPT_DIR/package-android.sh"
ln -s "$PRIVATE_SITE/src.next/out/AegisAndroid" "$PRIVATE_SITE/src.next/out/Redirected"
for selector in nested/AegisAndroid nested/../AegisAndroid Redirected bad..name; do
  case "$selector" in
    */*) expected='physical direct child' ;;
    *) expected='requires protected site registration' ;;
  esac
  expect_failure 'Private packaging accepted an invalid rotated output selector' "$expected" \
    env CHROMIUM_ROOT="$PRIVATE_SITE" CHROMIUM_SRC="$PRIVATE_SITE/src.next" \
      OUT_DIR="$PRIVATE_SITE/src.next/out/$selector" AEGIS_ANDROID_PRIVATE_BUILD_ROOT="$PRIVATE_STORAGE" \
      DIST_DIR="$TEST_ROOT/private-dist" bash "$SCRIPT_DIR/package-android.sh"
done
[[ "$(cat "$PRIVATE_SITE/src.next/out/AegisAndroid/apks/ChromePublic.apk")" == stale-public-apk ]] || fail 'Private packaging changed stale public output'
[[ ! -e "$TEST_ROOT/private-dist" ]] || fail 'Failed private packaging published a distribution'

# Stub only the snapshot CLI to exercise the package checkpoints and wire format.
SNAPSHOT_BIN="$TEST_ROOT/snapshot-bin"
SNAPSHOT_CASE="$TEST_ROOT/snapshot-case"
SNAPSHOT_CALLS="$SNAPSHOT_CASE/calls"
SNAPSHOT_DIST="$SNAPSHOT_CASE/dist"
SNAPSHOT_NODE="$SNAPSHOT_CASE/node-reached"
SNAPSHOT_SOURCE="$(cd "$PRIVATE_JOB/src" && pwd -P)"
REAL_PYTHON="$(command -v python3)"
mkdir -p "$SNAPSHOT_BIN" "$SNAPSHOT_CASE"
cat > "$SNAPSHOT_BIN/python3" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
if [[ "${1:-}" != -B || "${2:-}" != */android_build_snapshot.py ]]; then
  exec "$REAL_PYTHON" "$@"
fi
if [[ "$#" -ne 10 || "$9" != --resolve || "${10}" != paths ]]; then
  echo 'Unexpected private snapshot resolver invocation' >&2
  exit 1
fi
printf 'paths\n' >> "$SNAPSHOT_CALLS"
output="$SNAPSHOT_SOURCE/out/AegisAndroid"
case "$SNAPSHOT_RESPONSE" in
  missing) printf '%s\n' "$SNAPSHOT_SOURCE" ;;
  extra) printf '%s\n%s\n\n' "$SNAPSHOT_SOURCE" "$output" ;;
  cr) printf '%s\n%s\r\n' "$SNAPSHOT_SOURCE" "$output" ;;
  nul) printf '%s\n%s\000\n' "$SNAPSHOT_SOURCE" "$output" ;;
  *)
    if [[ "$SNAPSHOT_RESPONSE" == changed && -e "$FAKE_NODE_REACHED" ]]; then
      output+=.changed
    fi
    printf '%s\n%s\n' "$SNAPSHOT_SOURCE" "$output"
    if [[ "$SNAPSHOT_RESPONSE" == failed ]]; then
      echo 'Synthetic snapshot lookup failed' >&2
      exit 1
    fi
    ;;
esac
EOF
chmod +x "$SNAPSHOT_BIN/python3"
package_snapshot_fixture() {
  env PATH="$SNAPSHOT_BIN:$FAKE_BIN:$PATH" REAL_PYTHON="$REAL_PYTHON" \
    SNAPSHOT_SOURCE="$SNAPSHOT_SOURCE" SNAPSHOT_CALLS="$SNAPSHOT_CALLS" SNAPSHOT_RESPONSE="$1" \
    CHROMIUM_ROOT="$PRIVATE_SITE" CHROMIUM_SRC="$PRIVATE_SITE/src" \
    OUT_DIR="$PRIVATE_SITE/src/out/AegisAndroid" AEGIS_ANDROID_PRIVATE_BUILD_ROOT="$PRIVATE_STORAGE" \
    DIST_DIR="$SNAPSHOT_DIST" EXPECTED_CHROMIUM_SRC="$SNAPSHOT_SOURCE" \
    FAKE_NODE_REACHED="$SNAPSHOT_NODE" FAKE_NODE_MODE=success bash "$SCRIPT_DIR/package-android.sh"
}
for response in missing extra cr nul failed; do
  : > "$SNAPSHOT_CALLS"
  expected='Invalid Android snapshot path response'
  if [[ "$response" == failed ]]; then expected='Synthetic snapshot lookup failed'; fi
  expect_failure "Private packaging accepted snapshot response: $response" "$expected" \
    package_snapshot_fixture "$response"
  [[ "$(cat "$SNAPSHOT_CALLS")" == paths && ! -e "$SNAPSHOT_NODE" && ! -e "$SNAPSHOT_DIST" ]] || \
    fail "Invalid snapshot response advanced past the first checkpoint: $response"
done
: > "$SNAPSHOT_CALLS"
expect_failure 'Private packaging published after the snapshot output path changed' \
  'Android snapshot paths changed during packaging' package_snapshot_fixture changed
[[ "$(cat "$SNAPSHOT_CALLS")" == $'paths\npaths\npaths' && -f "$SNAPSHOT_NODE" && ! -e "$SNAPSHOT_DIST" ]] || \
  fail 'Changed snapshot output was not rejected after identity and before publication'
rm "$SNAPSHOT_NODE"
: > "$SNAPSHOT_CALLS"
package_snapshot_fixture valid >/dev/null
[[ "$(cat "$SNAPSHOT_CALLS")" == $'paths\npaths\npaths' && -f "$SNAPSHOT_NODE" ]] || \
  fail 'Private packaging did not resolve exactly once at each checkpoint'
cmp "$SNAPSHOT_DIST/GCSA-aegis.apk" "$SNAPSHOT_SOURCE/out/AegisAndroid/apks/ChromePublic.apk"

mv "$PRIVATE_SITE"/.aegis-producer-site-*/.aegis-private-build-AegisAndroid.json "$TEST_ROOT/saved-intent"
chmod 755 "$PRIVATE_SITE"/.aegis-producer-site-*
expect_failure 'Anomalous coordination fell back to a public APK' \
  'Restore AEGIS_ANDROID_PRIVATE_BUILD_ROOT' \
  env -u AEGIS_ANDROID_PRIVATE_BUILD_ROOT PATH="$FAKE_BIN:$PATH" CHROMIUM_ROOT="$PRIVATE_SITE" \
    DIST_DIR="$TEST_ROOT/no-proof-dist" FAKE_NODE_REACHED="$TEST_ROOT/no-proof-node" \
    FAKE_NODE_MODE=success bash "$SCRIPT_DIR/package-android.sh"
[[ ! -e "$TEST_ROOT/no-proof-dist" && ! -e "$TEST_ROOT/no-proof-node" ]] || fail 'Missing proof mutated dist'

SUCCESS_CASE="$TEST_ROOT/success-case"
SUCCESS_DIST="$SUCCESS_CASE/dist"
SUCCESS_NODE="$SUCCESS_CASE/node-reached"
mkdir -p "$SUCCESS_CASE"
env PATH="$FAKE_BIN:$PATH" \
  CHROMIUM_ROOT="$PACKAGE_ROOT" \
  AEGIS_ANDROID_PRIVATE_BUILD_ROOT="$TEST_ROOT/irrelevant-private-root" \
  DIST_DIR="$SUCCESS_DIST" \
  FAKE_NODE_REACHED="$SUCCESS_NODE" \
  FAKE_NODE_MODE=success \
  bash "$SCRIPT_DIR/package-android.sh" --legacy-unbound-apk >/dev/null
[[ -f "$SUCCESS_NODE" ]] || fail "合法路径未调用 identity"
versions="$(python3 "$SCRIPT_DIR/verify-build-source.py" --android-package-inputs versions)"
read -r chromium_version product_version <<< "$versions"
[[ -f "$SUCCESS_DIST/GCSA-aegis-$product_version-chromium-$chromium_version-android-arm64.apk" ]] || \
  fail "具名 APK 没有使用 Android 独立 pin 和产品版本"
[[ "$(cat "$SUCCESS_DIST/GCSA-aegis.apk")" == "representative-apk" ]] || \
  fail "代表性 APK 内容不匹配"
[[ "$(find "$SUCCESS_DIST" -mindepth 1 -maxdepth 1 -type f | wc -l | tr -d ' ')" == "4" ]] || \
  fail "合法路径未发布完整 APK 与 identity"
[[ ! -e "$SUCCESS_CASE/.aegis-android-package.lock" ]] || fail "合法路径残留了 lock"

OTHER_SITE="$TEST_ROOT/other-site"
mkdir -p "$OTHER_SITE/src/out/AegisAndroid/apks"
cp "$APK_SRC" "$OTHER_SITE/src/out/AegisAndroid/apks/ChromePublic.apk"
expect_failure 'Explicit site accepted a different same-UID checkout' 'specified CHROMIUM_ROOT' \
  env PATH="$FAKE_BIN:$PATH" CHROMIUM_ROOT="$PACKAGE_ROOT" CHROMIUM_SRC="$OTHER_SITE/src" \
    DIST_DIR="$TEST_ROOT/wrong-site-dist" FAKE_NODE_REACHED="$TEST_ROOT/wrong-site-node" \
    bash "$SCRIPT_DIR/package-android.sh"
[[ ! -e "$TEST_ROOT/wrong-site-dist" && ! -e "$TEST_ROOT/wrong-site-node" ]]

# Run the real identity CLI with independent Chromium/V8 Git histories. The
# Android pin is deliberately different from the missing desktop pin.
identity_product="$TEST_ROOT/identity-product"
identity_browser="$identity_product/apps/browser"
identity_site="$TEST_ROOT/identity-site"
identity_src="$identity_site/src"
identity_out="$identity_src/out/AegisAndroid"
mkdir -p "$identity_browser"/{args,ci-pins,config,scripts/ci,patches-android/v8} "$identity_src/v8"
cp "$SCRIPT_DIR"/{aegis-mac-app.mjs,android-build-profile.sh,android_version.py,apply-patches.sh,build-android.sh,common.sh,macos_sparkle.py,package-android.sh,patch-lineage.mjs,release-contract.py,status.sh,verify-build-source.py,write-build-identity.mjs} \
  "$identity_browser/scripts/"
cp "$SCRIPT_DIR"/ci/{android_apk.py,android_build_snapshot.py,android_cipd.py,candidate.py} "$identity_browser/scripts/ci/"
printf '%s\n' 'test -d "$2"' > "$identity_browser/scripts/build-android-access-core.sh"
printf '%s\n' 'exit 0' > "$identity_browser/scripts/build-android-torrent.sh"
printf '%s\n' 'import sys; sys.exit(0)' > "$identity_browser/scripts/verify-file-viewer-resources.py"
# Use fixed fixture metadata so production version bumps do not change this test.
sed -e 's/^android_override_version_name = .*/android_override_version_name = "Ver 7.5 (346)"/' \
  -e 's/^android_override_version_code = .*/android_override_version_code = "2007000346"/' \
  "$SCRIPT_DIR/../args/aegis-android.gn" > "$identity_browser/args/aegis-android.gn"
cp "$SCRIPT_DIR/../config/source-identity-excludes" "$identity_browser/config/"
fixture_git() {
  git -c user.name=Fixture -c user.email=fixture@example.invalid -C "$@"
}
fixture_git "$identity_src/v8" init -q
printf 'v8 base\n' > "$identity_src/v8/input"
fixture_git "$identity_src/v8" add input
fixture_git "$identity_src/v8" commit -qm 'V8 pin'
v8_base="$(fixture_git "$identity_src/v8" rev-parse HEAD)"
printf 'v8 patched\n' > "$identity_src/v8/input"
fixture_git "$identity_src/v8" commit -qam 'V8 patch'
fixture_git "$identity_src/v8" format-patch -1 --stdout > "$identity_browser/patches-android/v8/0001-fixture.patch"
printf '0001-fixture.patch\n' > "$identity_browser/patches-android/v8/series"
fixture_git "$identity_src" init -q
printf '/out/\n/buildtools/\n/third_party/\n' > "$identity_src/.gitignore"
printf 'chromium base\n' > "$identity_src/input"
fixture_git "$identity_src" add .gitignore input
fixture_git "$identity_src" update-index --add --cacheinfo "160000,$v8_base,v8"
fixture_git "$identity_src" commit -qm 'Android Chromium pin'
chromium_base="$(fixture_git "$identity_src" rev-parse HEAD)"
printf 'chromium patched\n' > "$identity_src/input"
version_header=chrome/browser/ui/webui/help/aegis_github_update.h
mkdir -p "$identity_src/$(dirname "$version_header")"
cat > "$identity_src/$version_header" <<'VERSION'
inline constexpr char kProductVersion[] = "7.5.0.346";
inline constexpr char kProductVersionLabel[] = "Ver 7.5 (346)";
VERSION
fixture_git "$identity_src" add input "$version_header"
fixture_git "$identity_src" commit -qm 'Android Chromium patch'
fixture_git "$identity_src" format-patch -1 --stdout > "$identity_browser/patches-android/0001-fixture.patch"
printf '0001-fixture.patch\n' > "$identity_browser/patches-android/series"
printf '{"version":"158.0.0.92","commit":"%s","patchDirectory":"patches-android"}\n' "$chromium_base" \
  > "$identity_browser/ci-pins/android.json"
printf '.chromium-root\n' > "$identity_product/.gitignore"
printf '%s\n' "$identity_site" > "$identity_browser/.chromium-root"
printf '158.0.0.92\n' > "$identity_browser/CHROMIUM_VERSION"
printf "target_os = ['android']\n" > "$identity_site/.gclient"
fixture_git "$identity_product" init -q
fixture_git "$identity_product" add apps
fixture_git "$identity_product" add .gitignore
fixture_git "$identity_product" commit -qm 'Fixture product commit'
for tool in buildtools/linux64/gn buildtools/mac/gn third_party/ninja/ninja \
    third_party/llvm-build/Release+Asserts/bin/{clang,ld.lld,ld64.lld}; do
  mkdir -p "$(dirname "$identity_src/$tool")"
  cat > "$identity_src/$tool" <<'TOOL'
#!/usr/bin/env bash
if [ "$1" = format ]; then cat; else echo fixture-tool; fi
TOOL
  chmod 755 "$identity_src/$tool"
done
fixture_aapt="$identity_src/third_party/android_build_tools/aapt2/cipd/aapt2"
mkdir -p "$(dirname "$fixture_aapt")"
cat > "$fixture_aapt" <<'TOOL'
#!/usr/bin/env bash
set -eu
[[ "$#" == 3 && "$1" == dump && "$2" == badging && -f "$3" ]]
printf '%s\n' "package: name='com.gcsa.aegis' versionCode='2007000346' versionName='Ver 7.5 (346)'"
printf "native-code: '%s'\n" "${FIXTURE_APK_ABI:-arm64-v8a}"
TOOL
chmod 755 "$fixture_aapt"
mkdir -p "$identity_out/apks"
cp "$identity_browser/args/aegis-android.gn" "$identity_out/args.gn"
printf '# fixture graph\n' > "$identity_out/build.ninja"
python3 -ISB - "$TEST_ROOT" <<'PY'
from pathlib import Path
import sys
from zipfile import ZipFile

for name in ('historical', 'compiled', 'partial'):
    with ZipFile(Path(sys.argv[1]) / f'{name}.apk', 'w') as archive:
        archive.writestr('AndroidManifest.xml', f'<manifest package="fixture.{name}"/>')
PY
identity_apk="$identity_out/apks/ChromePublic.apk"
identity_receipt="$identity_out/.aegis-apk-build.json"
cp "$TEST_ROOT/historical.apk" "$identity_apk"
identity_package() {
  local dist="$1"
  shift
  env -u CHROMIUM_SRC -u OUT_DIR CHROMIUM_ROOT="$identity_site" DIST_DIR="$dist" \
    bash "$identity_browser/scripts/package-android.sh" "$@"
}
identity_status() {
  env -u CHROMIUM_SRC CHROMIUM_ROOT="${STATUS_SITE:-$identity_site}" \
    OUT_DIR="${STATUS_OUT:-$identity_out}" bash "$identity_browser/scripts/status.sh" --android
}
expect_status_receipt_failure() {
  local output expected
  if output="$(identity_status 2>&1)"; then
    fail "Android status accepted an invalid receipt: $1"
  fi
  for expected in '[OK]   Android 产物：' '[OK]   Android APK 新鲜度时间戳=' "$@"; do
    if [[ "$output" != *"$expected"* ]]; then
      printf 'FAIL: Android status did not report %s\n%s\n' "$expected" "$output" >&2
      exit 1
    fi
  done
}

# The independent .chromium-root selects the site, even if the environment
# points at another same-account checkout with its own output.
test_wrong_site="$TEST_ROOT/identity-alternative"
mkdir -p "$test_wrong_site/src/out/AegisAndroid/apks"
cp "$APK_SRC" "$test_wrong_site/src/out/AegisAndroid/apks/ChromePublic.apk"
expect_failure 'First package initialized a different same-account site' 'configured site and active source' \
  env -u CHROMIUM_SRC -u OUT_DIR CHROMIUM_ROOT="$test_wrong_site" DIST_DIR="$TEST_ROOT/wrong-anchor-dist" \
  bash "$identity_browser/scripts/package-android.sh" --legacy-unbound-apk
[[ ! -e "$test_wrong_site/.aegis-cipd.lock" && ! -e "$TEST_ROOT/wrong-anchor-dist" ]]
registration="$identity_site/.aegis-android-site.json"
printf '{}\n' > "$registration"
# A same-UID fixture cannot represent a protected split-account site. Root
# owns the site but also owns src, so it reaches the distinct-sync-UID check.
registration_error='Protected Android site root requires trusted-administrator UID 0 ownership'
if (( EUID == 0 )); then
  registration_error='Android site root requires protected trusted-administrator ownership distinct from sync UID'
fi
expect_failure 'First package initialized a site with protected registration evidence' "$registration_error" \
  identity_package "$TEST_ROOT/registered-no-lock-dist" --legacy-unbound-apk
[[ ! -e "$identity_site/.aegis-cipd.lock" && ! -e "$TEST_ROOT/registered-no-lock-dist" &&
   "$(cat "$registration")" == '{}' ]] || fail 'Rejected first package changed the site or distribution'
rm "$registration"

env -u CHROMIUM_ROOT -u CHROMIUM_SRC -u OUT_DIR DIST_DIR="$TEST_ROOT/identity-dist" \
  bash "$identity_browser/scripts/package-android.sh" >/dev/null
[[ -f "$identity_site/.aegis-cipd.lock" && ! -e "$identity_out/.aegis-apk-build.json" ]]
expect_failure 'Package accepted the wrong APK ABI' 'ARM64' \
  env -u CHROMIUM_SRC -u OUT_DIR FIXTURE_APK_ABI=x86_64 CHROMIUM_ROOT="$identity_site" \
    DIST_DIR="$TEST_ROOT/wrong-abi-dist" bash "$identity_browser/scripts/package-android.sh"
[[ ! -e "$TEST_ROOT/wrong-abi-dist" ]]
identity_status > "$TEST_ROOT/historical-status.log"
grep -F 'historical-unbound' "$TEST_ROOT/historical-status.log"
[[ ! -e "$identity_receipt" ]]
# The explicit diagnostic site can differ from the package anchor.
diagnostic_site="$TEST_ROOT/diagnostic-site"
mkdir "$diagnostic_site"
cp -R "$identity_src" "$diagnostic_site/src"
mv "$diagnostic_site/src/out/AegisAndroid" "$diagnostic_site/src/out/AegisAndroidLocal"
touch "$diagnostic_site/.aegis-cipd.lock"
STATUS_SITE="$diagnostic_site" STATUS_OUT="$diagnostic_site/src/out/AegisAndroidLocal" \
  identity_status > "$TEST_ROOT/explicit-status.log"
grep -F 'historical-unbound' "$TEST_ROOT/explicit-status.log"
identity_package "$TEST_ROOT/legacy-flag-dist" --legacy-unbound-apk >/dev/null
cmp "$TEST_ROOT/identity-dist/GCSA-aegis.apk" "$TEST_ROOT/legacy-flag-dist/GCSA-aegis.apk"
touch "$test_wrong_site/.aegis-cipd.lock"
expect_failure 'Existing lock made a different checkout eligible for package' 'configured site and active source' \
  env -u CHROMIUM_SRC -u OUT_DIR CHROMIUM_ROOT="$test_wrong_site" DIST_DIR="$TEST_ROOT/wrong-anchor-dist" \
  bash "$identity_browser/scripts/package-android.sh"
[[ ! -e "$TEST_ROOT/wrong-anchor-dist" ]]
chmod 664 "$identity_out/build.ninja"
expect_failure 'Package accepted a group-writable graph' 'Untrusted legacy Android output' \
  identity_package "$TEST_ROOT/writable-graph-package-dist"
chmod 644 "$identity_out/build.ninja"
python3 -ISB - "$TEST_ROOT/identity-dist" "$chromium_base" "$v8_base" <<'PY'
import json
from pathlib import Path
import sys
directory = Path(sys.argv[1])
identity, = directory.glob('*.build-identity.json')
document = json.loads(identity.read_bytes())
source = document['source']
assert source['chromiumVersion'] == '158.0.0.92'
assert source['chromiumBase'] == sys.argv[2] and source['v8']['base'] == sys.argv[3]
assert document['build']['target'] == 'chrome_public_apk'
assert document['build']['expectedGnArgsMatch']
assert document['binding']['sourceArtifactBinding'] is False
assert document['binding']['trustedBuildAttestation'] is False
artifacts = document['artifacts']
assert {apk['name'] for apk in artifacts} == {
    'GCSA-aegis-7.5.0.346-chromium-158.0.0.92-android-arm64.apk', 'GCSA-aegis.apk',
}
assert len(artifacts) == 2 and artifacts[0]['sha256'] == artifacts[1]['sha256']
for apk in artifacts:
    assert apk['androidManifest'] == {
        'applicationId': 'com.gcsa.aegis', 'versionName': 'Ver 7.5 (346)',
        'versionCode': 2007000346, 'abi': 'arm64-v8a',
    }
assert (directory / (identity.name + '.sha256')).is_file()
PY

# Drive the ordinary build and package CLIs with real Git/pins/receipts and
# fixture GN/Ninja. The old shared graph has formal args but candidate bytes.
build_bin="$TEST_ROOT/build-bin"
mkdir "$build_bin"
cat > "$build_bin/uname" <<'TOOL'
#!/usr/bin/env bash
case "$1" in -s) echo Linux ;; -m) echo x86_64 ;; esac
TOOL
cat > "$identity_src/buildtools/linux64/gn" <<'TOOL'
#!/usr/bin/env bash
set -eu
case "$1" in
  format) cat ;;
  gen)
    printf '%s\n' "${3#--args=}" > "$2/args.gn"
    printf '# rebuilt official graph\n' > "$2/build.ninja" ;;
  args)
    printf '%s\n' '[{"name":"aegis_android_internal_access_options","default":{"value":"false"}},{"name":"aegis_android_access_product_channel","default":{"value":"\"debug\""}},{"name":"android_channel","default":{"value":"\"dev\""}},{"name":"chrome_public_manifest_package","default":{"value":"\"com.gcsa.aegis\""}},{"name":"host_cpu","default":{"value":"\"x64\""}},{"name":"target_os","default":{"value":"\"android\""}},{"name":"target_cpu","default":{"value":"\"arm64\""}}]' ;;
  *) echo fixture-tool ;;
esac
TOOL
cat > "$build_bin/autoninja" <<'TOOL'
#!/usr/bin/env bash
set -eu
test "$3" = chrome_public_apk
grep -qx '# rebuilt official graph' "$2/build.ninja"
test ! -e "$2/apks/ChromePublic.apk"
case "${FIXTURE_BUILD:-success}" in
  success) cp "$FIXTURE_APK_DIR/compiled.apk" "$2/apks/ChromePublic.apk" ;;
  fail) cp "$FIXTURE_APK_DIR/partial.apk" "$2/apks/ChromePublic.apk"; exit 23 ;;
esac
TOOL
chmod +x "$build_bin/uname" "$build_bin/autoninja"
mkdir "$TEST_ROOT/caller-bin"
cat > "$TEST_ROOT/caller-bin/autoninja" <<'TOOL'
#!/usr/bin/env bash
echo 'Caller PATH selected the wrong Ninja launcher' >&2
exit 99
TOOL
chmod 755 "$TEST_ROOT/caller-bin/autoninja"
identity_build() {
  env -u OUT_DIR -u AEGIS_ANDROID_PRIVATE_JOB CHROMIUM_ROOT="$identity_site" \
    FIXTURE_APK_DIR="$TEST_ROOT" \
    PATH="$TEST_ROOT/caller-bin:$build_bin:$PATH" DEPOT_TOOLS_DIR="$build_bin" AEGIS_ANDROID_MIN_FREE_GB=0 \
    bash "$identity_browser/scripts/build-android.sh"
}
expect_failure 'Build accepted a different same-account site with a lock' 'configured site and active source' \
  env CHROMIUM_ROOT="$test_wrong_site" PATH="$build_bin:$PATH" \
    bash "$identity_browser/scripts/build-android.sh"
chmod 664 "$identity_out/build.ninja"
expect_failure 'Build reused a group-writable graph' 'Untrusted legacy Android output' identity_build
chmod 644 "$identity_out/build.ninja"
[[ ! -e "$identity_out/.aegis-apk-build.json" ]]
rm "$identity_site/.aegis-cipd.lock"
identity_build > "$TEST_ROOT/build.log"
identity_package "$TEST_ROOT/bound-dist" > "$TEST_ROOT/bound-package.log"
grep -F 'Verified local APK build receipt SHA-256' "$TEST_ROOT/bound-package.log"
identity_status > "$TEST_ROOT/bound-status.log"
receipt_sha="$(awk '/Verified local APK build receipt SHA-256/ {print $NF}' "$TEST_ROOT/bound-package.log")"
grep -F "Android APK build receipt SHA-256 $receipt_sha" "$TEST_ROOT/bound-status.log"
cmp "$TEST_ROOT/bound-dist/GCSA-aegis.apk" "$identity_out/apks/ChromePublic.apk"
python3 -ISB - "$identity_site" "$identity_out" <<'PY'
from pathlib import Path
import stat
import sys
site, output = map(Path, sys.argv[1:])
for path in (site / '.aegis-cipd.lock', output / 'args.gn', output / 'build.ninja', output / 'apks/ChromePublic.apk'):
    assert stat.S_IMODE(path.stat().st_mode) == 0o644, path
PY
printf '{"sourceRoot":"%s"}\n' "$identity_src" > "$TEST_ROOT/runner.json"
mv "$identity_browser/.chromium-root" "$TEST_ROOT/saved-marker"
rm "$identity_site/.aegis-cipd.lock"
AEGIS_CI_CONFIG="$TEST_ROOT/runner.json" identity_package "$TEST_ROOT/runner-dist" >/dev/null
[[ -f "$identity_site/.aegis-cipd.lock" ]]
env -u AEGIS_CI_CONFIG CHROMIUM_ROOT="$identity_site" OUT_DIR="$identity_out" \
  bash "$identity_browser/scripts/status.sh" --android > "$TEST_ROOT/unconfigured-status.log"
grep -F "Android APK build receipt SHA-256 $receipt_sha" "$TEST_ROOT/unconfigured-status.log"
mv "$TEST_ROOT/saved-marker" "$identity_browser/.chromium-root"
python3 -ISB - "$identity_site" "$identity_browser/scripts" "$build_bin" "$TEST_ROOT" <<'PY'
import fcntl
import os
from pathlib import Path
import subprocess
import sys

site, scripts, tools, root = map(Path, sys.argv[1:])
lock = site / '.aegis-cipd.lock'
xtrace = []
for variable in ('BASH_XTRACEFD', 'KCOV_BASH_XTRACEFD'):
    raw_fd = os.environ.get(variable, '')
    if raw_fd.isdigit():
        candidate_fd = int(raw_fd)
        try:
            os.fstat(candidate_fd)
        except OSError:
            continue
        if candidate_fd not in xtrace:
            xtrace.append(candidate_fd)
xtrace = tuple(xtrace)
env = dict(os.environ, CHROMIUM_ROOT=str(site), DIST_DIR=str(root / 'inherited-dist'),
           PATH=f'{tools}:{os.environ["PATH"]}', AEGIS_ANDROID_MIN_FREE_GB='0')
with lock.open('rb') as lease:
    fd = lease.fileno()
    inherited = tuple(dict.fromkeys((fd, *xtrace)))
    env.update(AEGIS_CHROMIUM_SITE_LOCK_FD=str(fd), AEGIS_CHROMIUM_SITE_LOCK_MODE='exclusive')
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    subprocess.run(['bash', scripts / 'package-android.sh'], env=env, pass_fds=inherited, check=True,
                   stdout=subprocess.DEVNULL)
    status_env = dict(env, PATH=os.environ['PATH'])
    blocked = subprocess.run(['bash', scripts / 'status.sh', '--android'],
                             env={k: v for k, v in status_env.items() if not k.startswith('AEGIS_CHROMIUM_SITE_LOCK_')},
                             pass_fds=xtrace, capture_output=True, text=True)
    assert blocked.returncode and 'site read lease unavailable' in blocked.stdout, blocked.stdout + blocked.stderr
    status = subprocess.run(['bash', scripts / 'status.sh', '--android'], env=status_env, pass_fds=inherited,
                            capture_output=True, text=True)
    assert status.returncode == 0 and 'Android APK build receipt SHA-256' in status.stdout, status.stdout + status.stderr
    with lock.open('rb') as independent:
        try:
            fcntl.flock(independent.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            pass
        else:
            raise AssertionError('package downgraded its inherited exclusive flock')
    fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    env['AEGIS_CHROMIUM_SITE_LOCK_MODE'] = 'shared'
    build = subprocess.run(['bash', scripts / 'build-android.sh'], env=env, pass_fds=inherited,
                           capture_output=True, text=True)
    assert build.returncode and 'require an exclusive inherited Chromium site lock' in build.stderr, build.stderr
PY
expect_failure 'Build accepted the isolated candidate output' 'safe physical direct child' \
  env CHROMIUM_ROOT="$identity_site" OUT_DIR="$identity_src/out/AegisAndroidCandidate" \
    PATH="$build_bin:$PATH" bash "$identity_browser/scripts/build-android.sh"
expect_failure 'Default build accepted reserved internal Access Options output' 'safe physical direct child' \
  env CHROMIUM_ROOT="$identity_site" OUT_DIR="$identity_src/out/AegisAndroidInternalAlpha" \
    PATH="$build_bin:$PATH" bash "$identity_browser/scripts/build-android.sh"
mkdir -p "$identity_src/out/AegisAndroidInternalAlpha/apks"
cp "$TEST_ROOT/compiled.apk" "$identity_src/out/AegisAndroidInternalAlpha/apks/ChromePublic.apk"
expect_failure 'Package accepted internal Access Options output' 'Internal Android Access Options outputs cannot be packaged' \
  env -u CHROMIUM_SRC CHROMIUM_ROOT="$identity_site" OUT_DIR="$identity_src/out/AegisAndroidInternalAlpha" \
    DIST_DIR="$TEST_ROOT/internal-package-dist" bash "$identity_browser/scripts/package-android.sh"
rm -rf "$identity_src/out/AegisAndroidInternalAlpha"
cp "$TEST_ROOT/historical.apk" "$identity_apk"
expect_failure 'Package accepted modified APK despite the build receipt' 'does not match the build receipt' \
  identity_package "$TEST_ROOT/tampered-dist" --legacy-unbound-apk
[[ ! -e "$TEST_ROOT/tampered-dist" ]]
expect_status_receipt_failure 'does not match the build receipt'
cp "$TEST_ROOT/compiled.apk" "$identity_apk"
printf '# changed graph\n' >> "$identity_out/build.ninja"
expect_failure 'Package accepted a changed build graph' 'does not match the build receipt' \
  identity_package "$TEST_ROOT/wrong-graph-dist"
[[ ! -e "$TEST_ROOT/wrong-graph-dist" ]]
expect_status_receipt_failure 'does not match the build receipt'
printf '# rebuilt official graph\n' > "$identity_out/build.ninja"
cp "$identity_out/args.gn" "$TEST_ROOT/bound-args.gn"
printf '\n# changed args bytes with equivalent GN settings\n' >> "$identity_out/args.gn"
expect_status_receipt_failure 'does not match the build receipt'
cp "$TEST_ROOT/bound-args.gn" "$identity_out/args.gn"
# Advance the clean product checkout after the build selected its staging commit.
cp "$identity_out/.aegis-apk-build.json" "$TEST_ROOT/before-drift.json"
cat > "$build_bin/python3" <<'TOOL'
#!/usr/bin/env bash
set -eu
if [[ "$1" == */verify-build-source.py ]]; then
  "$REAL_PYTHON" "$@"
  git -C "$DRIFT_PRODUCT" -c user.name=Fixture -c user.email=fixture@example.invalid \
    commit --no-gpg-sign --allow-empty -qm 'Different product revision'
  exit 0
fi
exec "$REAL_PYTHON" "$@"
TOOL
chmod +x "$build_bin/python3"
DRIFT_PRODUCT="$identity_product" REAL_PYTHON="$REAL_PYTHON" \
  expect_failure 'Build accepted product drift before staging' 'does not match the Access core commit' identity_build
unlink "$build_bin/python3"
cmp "$TEST_ROOT/before-drift.json" "$identity_out/.aegis-apk-build.json"
cmp "$TEST_ROOT/compiled.apk" "$identity_apk"
expect_failure 'Package reused a receipt for another product commit' 'product, source or output changed' \
  identity_package "$TEST_ROOT/wrong-product-dist"
[[ ! -e "$TEST_ROOT/wrong-product-dist" ]]
expect_status_receipt_failure 'product, source or output changed'
fixture_git "$identity_product" reset --quiet --soft HEAD^
source_head="$(fixture_git "$identity_src" rev-parse HEAD)"
fixture_git "$identity_src" commit --amend --no-edit -q --date '2000-01-01T00:00:00Z'
touch "$identity_apk"
expect_failure 'Package reused a receipt for another verified source HEAD' 'product, source or output changed' \
  identity_package "$TEST_ROOT/wrong-source-dist"
[[ ! -e "$TEST_ROOT/wrong-source-dist" ]]
expect_status_receipt_failure 'product, source or output changed' 'checkout 等价重放的逐提交精确树/规范化 ID 匹配'
fixture_git "$identity_src" reset --quiet --soft "$source_head"

cp -R "$identity_out" "$identity_src/out/OtherOutput"
expect_failure 'Package reused a receipt for another output' 'product, source or output changed' \
  env CHROMIUM_ROOT="$identity_site" OUT_DIR="$identity_src/out/OtherOutput" \
    DIST_DIR="$TEST_ROOT/wrong-output-dist" bash "$identity_browser/scripts/package-android.sh"
mv "$identity_src/out/OtherOutput" "$identity_src/out/AegisAndroidCandidate"
expect_failure 'Package accepted the isolated candidate output even in historical mode' 'Reserved Android APK output' \
  env CHROMIUM_ROOT="$identity_site" OUT_DIR="$identity_src/out/AegisAndroidCandidate" \
    DIST_DIR="$TEST_ROOT/candidate-dist" bash "$identity_browser/scripts/package-android.sh" --legacy-unbound-apk
[[ ! -e "$TEST_ROOT/wrong-output-dist" && ! -e "$TEST_ROOT/candidate-dist" ]]

if FIXTURE_BUILD=fail identity_build > "$TEST_ROOT/failed-build.log" 2>&1; then
  fail 'Failed rebuild unexpectedly succeeded'
fi
expect_failure 'Failed build output was treated as historical or bound' 'receipt is not built' \
  identity_package "$TEST_ROOT/failed-build-dist" --legacy-unbound-apk
[[ ! -e "$TEST_ROOT/failed-build-dist" ]]
expect_status_receipt_failure 'receipt is not built'
expect_failure 'No-op Ninja claimed an old APK as freshly built' 'ChromePublic.apk' \
  env FIXTURE_BUILD=no-op CHROMIUM_ROOT="$identity_site" PATH="$build_bin:$PATH" \
    DEPOT_TOOLS_DIR="$build_bin" AEGIS_ANDROID_MIN_FREE_GB=0 bash "$identity_browser/scripts/build-android.sh"
[[ ! -e "$identity_out/apks/ChromePublic.apk" ]]

# Legacy packaging still uses the selected checkout and supports nested outputs.
LEGACY_PREVIOUS="$PACKAGE_ROOT/src.next"
mkdir -p "$LEGACY_PREVIOUS/out/nested/AegisAndroid/apks"
printf 'legacy-previous-apk\n' > "$LEGACY_PREVIOUS/out/nested/AegisAndroid/apks/ChromePublic.apk"
env -u AEGIS_ANDROID_PRIVATE_BUILD_ROOT PATH="$FAKE_BIN:$PATH" \
  CHROMIUM_ROOT="$PACKAGE_ROOT" CHROMIUM_SRC="$LEGACY_PREVIOUS" \
  OUT_DIR="$LEGACY_PREVIOUS/out/nested/AegisAndroid" DIST_DIR="$TEST_ROOT/legacy-previous-dist" \
  EXPECTED_CHROMIUM_SRC="$LEGACY_PREVIOUS" FAKE_NODE_REACHED="$TEST_ROOT/legacy-previous-node" \
  FAKE_NODE_MODE=success bash "$SCRIPT_DIR/package-android.sh" --legacy-unbound-apk >/dev/null
cmp "$TEST_ROOT/legacy-previous-dist/GCSA-aegis.apk" \
  "$LEGACY_PREVIOUS/out/nested/AegisAndroid/apks/ChromePublic.apk"

# A real Linux mount needs a matching registered site. /proc is available
# without creating a mount or requesting privileges on the CI worker.
if [[ "$(uname -s)" == Linux && -r /proc/self/mountinfo ]]; then
  expect_failure "未登记的挂载接受了 APK 打包" "Set CHROMIUM_ROOT to the registered site" \
    env CHROMIUM_ROOT="$TEST_ROOT/absent" CHROMIUM_SRC=/proc bash "$SCRIPT_DIR/package-android.sh"
fi

# 独立目录不必叫 src，但仍执行相同的目录与产物安全检查。
MOUNT_SRC="$TEST_ROOT/mounted-checkout"
mkdir -p "$MOUNT_SRC/out/AegisAndroid/apks" "$TEST_ROOT/mounted-case"
printf 'mounted-apk\n' > "$MOUNT_SRC/out/AegisAndroid/apks/ChromePublic.apk"
env PATH="$FAKE_BIN:$PATH" CHROMIUM_ROOT="$TEST_ROOT/absent" \
  CHROMIUM_SRC="$MOUNT_SRC" DIST_DIR="$TEST_ROOT/mounted-case/dist" \
  FAKE_NODE_REACHED="$TEST_ROOT/mounted-case/node-reached" FAKE_NODE_MODE=success \
  bash "$SCRIPT_DIR/package-android.sh" --legacy-unbound-apk >/dev/null
[[ "$(cat "$TEST_ROOT/mounted-case/dist/GCSA-aegis.apk")" == "mounted-apk" ]] || \
  fail "容器挂载目录没有被实际采用"
ln -s "$MOUNT_SRC" "$TEST_ROOT/mounted-link"
expect_failure "CHROMIUM_SRC 绕过了符号链接保护" "Chromium source must be a real directory" \
  env CHROMIUM_SRC="$TEST_ROOT/mounted-link" bash "$SCRIPT_DIR/package-android.sh"

# Exercise real bind aliases in a private mount namespace when the host permits
# it. All mounts and test data are confined to this fixture.
if [[ "$(uname -s)" == Linux ]] && command -v unshare >/dev/null; then
  namespace=(unshare --mount --propagation private)
  if ! "${namespace[@]}" true 2>/dev/null; then
    namespace=(unshare --user --map-root-user --mount --propagation private)
  fi
  # A mapped UID 0 still needs to see the trusted filesystem root as UID 0.
  # An unmapped root owner cannot host the valid legacy packaging fixtures.
  if "${namespace[@]}" bash -c '(( EUID != 0 )) || [[ -O / ]]' 2>/dev/null; then
    "${namespace[@]}" bash -s -- "$SCRIPT_DIR" "$TEST_ROOT" "$FAKE_BIN" <<'MOUNT_CASE'
set -euo pipefail
scripts=$1
root=$(cd "$2" && pwd -P)
export PATH="$3:$PATH" CHROMIUM_ROOT="$root/chromium" CHROMIUM_SRC="$root/alias/src"
export EXPECTED_CHROMIUM_SRC="$CHROMIUM_ROOT/src" FAKE_NODE_MODE=success FAKE_NODE_REACHED="$root/bind-node"
mkdir -p "$CHROMIUM_SRC"
mount --bind "$CHROMIUM_ROOT/src" "$CHROMIUM_SRC"
if DIST_DIR="$CHROMIUM_SRC/dist" bash "$scripts/package-android.sh" > "$root/overlap.log" 2>&1; then
  exit 1
fi
grep -F 'DIST_DIR must not overlap' "$root/overlap.log"
[[ ! -e "$FAKE_NODE_REACHED" && ! -e "$CHROMIUM_ROOT/src/dist" ]]
DIST_DIR="$root/bind-dist" bash "$scripts/package-android.sh" --legacy-unbound-apk
cmp "$root/bind-dist/GCSA-aegis.apk" "$CHROMIUM_ROOT/src/out/AegisAndroid/apks/ChromePublic.apk"
# Hide the output in the alias view. Relative paths must select the build
# from the registered source just as an absolute path would.
mkdir "$root/empty-output"
mount --bind "$root/empty-output" "$CHROMIUM_SRC/out"
(
  cd "$CHROMIUM_SRC"
  OUT_DIR=./out/./AegisAndroid DIST_DIR="$root/relative-bind-dist" bash "$scripts/package-android.sh" --legacy-unbound-apk
)
cmp "$root/relative-bind-dist/GCSA-aegis.apk" "$CHROMIUM_ROOT/src/out/AegisAndroid/apks/ChromePublic.apk"
if CHROMIUM_ROOT="$root/alias" DIST_DIR="$root/wrong-lock-dist" bash "$scripts/package-android.sh" > "$root/wrong-lock.log" 2>&1; then
  exit 1
fi
grep -F 'registered site for a mounted Android source' "$root/wrong-lock.log"
[[ ! -e "$root/wrong-lock-dist" && ! -e "$root/alias/.aegis-cipd.lock" ]]
for marker in absent present; do
  if [[ "$marker" == present ]]; then touch "$root/alias/.gclient"; fi
  if CHROMIUM_ROOT="$root/alias" bash -c 'source "$1/common.sh"; lock_registered_checkout_for_change' fixture "$scripts" > "$root/patch-alias.log" 2>&1; then
    exit 1
  fi
  grep -F 'registered site for a mounted Android source' "$root/patch-alias.log"
done
# A non-recursive site bind has the same lock and src inode, but hides
# the producer's separate output mount. Only complete views can copy this APK.
mkdir -p "$root/site-view" "$root/live-out/AegisAndroid/apks" "$root/recursive-view"
printf 'current mounted APK\n' > "$root/live-out/AegisAndroid/apks/ChromePublic.apk"
mount --bind "$root/live-out" "$CHROMIUM_ROOT/src/out"
if DIST_DIR="$root/foreign-dist" bash "$scripts/package-android.sh" > "$root/foreign-mount.log" 2>&1; then
  echo 'Packaging accepted output from a different site' >&2
  exit 1
fi
grep -F 'mounted from outside its registered site' "$root/foreign-mount.log"
[[ ! -e "$root/foreign-dist" ]]
umount "$CHROMIUM_ROOT/src/out"
# This volume represents a protected producer output directory.
mount -t tmpfs -o size=8m,mode=0755 tmpfs "$CHROMIUM_ROOT/src/out"
cp -R "$root/live-out/AegisAndroid" "$CHROMIUM_ROOT/src/out/"
mount --bind "$CHROMIUM_ROOT" "$root/site-view"
mount --rbind "$CHROMIUM_ROOT" "$root/recursive-view"
if CHROMIUM_ROOT="$root/site-view" CHROMIUM_SRC="$root/site-view/src" \
    EXPECTED_CHROMIUM_SRC="$root/site-view/src" FAKE_NODE_REACHED="$root/stale-view-node" \
    DIST_DIR="$root/stale-dist" bash "$scripts/package-android.sh" > "$root/stale-view.log" 2>&1; then
  echo 'Site alias packaged the APK underneath the output mount' >&2
  exit 1
fi
grep -F 'registered Android mount view' "$root/stale-view.log"
[[ ! -e "$root/stale-view-node" && ! -e "$root/stale-dist" ]]
for name in chromium recursive-view; do
  CHROMIUM_ROOT="$root/$name" CHROMIUM_SRC="$root/$name/src" EXPECTED_CHROMIUM_SRC="$root/$name/src" \
    DIST_DIR="$root/$name-dist" bash "$scripts/package-android.sh" --legacy-unbound-apk
  cmp "$root/$name-dist/GCSA-aegis.apk" "$root/live-out/AegisAndroid/apks/ChromePublic.apk"
done
# The distribution parent can have a different pathname for the output volume.
# Both a new child and an existing mounted destination must remain untouched.
for dest in "$root/recursive-view/src/out/distribution" "$root/recursive-view/src/out"; do
  if DIST_DIR="$dest" FAKE_NODE_REACHED="$root/dist-mount-node" bash "$scripts/package-android.sh" > "$root/dist-mount.log" 2>&1; then
    echo 'Packaging accepted a distribution on its producer output' >&2
    exit 1
  fi
  grep -F 'DIST_DIR must not overlap Chromium source or Android build output' "$root/dist-mount.log"
done
[[ ! -e "$CHROMIUM_ROOT/src/out/distribution" && ! -e "$CHROMIUM_ROOT/src/out/.aegis-android-package.lock" && ! -e "$root/dist-mount-node" ]]
# A complete APK view still needs the same GN inputs as its producer.
args="$CHROMIUM_ROOT/src/out/AegisAndroid/args.gn"
printf 'is_debug = false\n' > "$args"
printf 'is_debug = true\n' > "$root/producer-args.gn"
mount --bind "$root/producer-args.gn" "$args"
if CHROMIUM_ROOT="$root/recursive-view" CHROMIUM_SRC="$root/recursive-view/src" \
    EXPECTED_CHROMIUM_SRC="$root/recursive-view/src" DIST_DIR="$root/identity-view-dist" \
    FAKE_NODE_REACHED="$root/identity-view-node" bash "$scripts/package-android.sh" > "$root/identity-view.log" 2>&1; then
  echo 'Packaging accepted a different view of the producer identity inputs' >&2
  exit 1
fi
grep -F 'registered Android mount view' "$root/identity-view.log"
[[ ! -e "$root/identity-view-node" && ! -e "$root/identity-view-dist" ]]
umount "$args"
# Writers must see the build lock on the producer's output volume. A
# source-only mount must also be rejected at the normal sync entry point.
python3 -IB - "$scripts/ci" "$root/site-view" <<'CANDIDATE_VIEW'
from pathlib import Path
import sys
sys.path.insert(0, sys.argv[1])
from candidate import candidate_checkout
lock = Path(sys.argv[2]) / '.aegis-ci-lock'
try:
    with candidate_checkout(lock, True):
        raise SystemExit('Candidate accepted a hidden producer output mount')
except ValueError as error:
    assert 'registered Android mount view' in str(error), error
assert not lock.exists()
CANDIDATE_VIEW
mkdir -p "$root/sync-tools"
cat > "$root/sync-tools/gclient" <<'SYNC_WORKER'
#!/usr/bin/env bash
touch "$SYNC_WORKER_CALLED"
exit 1
SYNC_WORKER
chmod +x "$root/sync-tools/gclient"
if CHROMIUM_ROOT="$root/alias" DEPOT_TOOLS_DIR="$root/sync-tools" SYNC_WORKER_CALLED="$root/alias-worker" \
    PATH="$root/sync-tools:$PATH" bash "$scripts/fetch-chromium.sh" --sync-only > "$root/site-sync.log" 2>&1; then
  echo 'Sync accepted a source-only mount' >&2
  exit 1
fi
grep -F 'registered site for a mounted Android source' "$root/site-sync.log"
[[ ! -e "$root/alias-worker" ]]
printf 'PASS: mounted APK identity, whole-site output views and patch-site selection\n'
MOUNT_CASE
  else
    echo 'SKIP: private mount namespace with trusted root ownership unavailable'
  fi
fi

printf 'PASS: Android package path and publish guards\n'
