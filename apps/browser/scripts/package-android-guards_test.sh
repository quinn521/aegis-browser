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

expect_failure "只读打包不应创建站点锁" "sync account provision" \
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
    bash "$SCRIPT_DIR/package-android.sh"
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
for selected in "$PRIVATE_SITE/src" "$PRIVATE_ALIAS/src.next"; do
  expect_failure 'Private packaging did not reach the real identity gate' 'private Android identity failed' \
    env CHROMIUM_ROOT="$PRIVATE_SITE" CHROMIUM_SRC="$selected" OUT_DIR="$selected/out/./AegisAndroid" \
      AEGIS_ANDROID_PRIVATE_BUILD_ROOT="$PRIVATE_STORAGE" DIST_DIR="$TEST_ROOT/private-dist" \
      bash "$SCRIPT_DIR/package-android.sh"
done
ln -s "$PRIVATE_SITE/src.next/out/AegisAndroid" "$PRIVATE_SITE/src.next/out/Redirected"
for selector in nested/AegisAndroid nested/../AegisAndroid Redirected bad..name; do
  expect_failure 'Private packaging accepted an invalid rotated output selector' 'physical direct child' \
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
expect_failure 'Coordinated site fell back to a public APK without its proof or private root' \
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

# Legacy packaging still uses the selected checkout and supports nested outputs.
LEGACY_PREVIOUS="$PACKAGE_ROOT/src.next"
mkdir -p "$LEGACY_PREVIOUS/out/nested/AegisAndroid/apks"
printf 'legacy-previous-apk\n' > "$LEGACY_PREVIOUS/out/nested/AegisAndroid/apks/ChromePublic.apk"
env -u AEGIS_ANDROID_PRIVATE_BUILD_ROOT PATH="$FAKE_BIN:$PATH" \
  CHROMIUM_ROOT="$PACKAGE_ROOT" CHROMIUM_SRC="$LEGACY_PREVIOUS" \
  OUT_DIR="$LEGACY_PREVIOUS/out/nested/AegisAndroid" DIST_DIR="$TEST_ROOT/legacy-previous-dist" \
  EXPECTED_CHROMIUM_SRC="$LEGACY_PREVIOUS" FAKE_NODE_REACHED="$TEST_ROOT/legacy-previous-node" \
  FAKE_NODE_MODE=success bash "$SCRIPT_DIR/package-android.sh" >/dev/null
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
  bash "$SCRIPT_DIR/package-android.sh" >/dev/null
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
  if "${namespace[@]}" true 2>/dev/null; then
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
DIST_DIR="$root/bind-dist" bash "$scripts/package-android.sh"
cmp "$root/bind-dist/GCSA-aegis.apk" "$CHROMIUM_ROOT/src/out/AegisAndroid/apks/ChromePublic.apk"
# Hide the output in the alias view. Relative paths must select the build
# from the registered source just as an absolute path would.
mkdir "$root/empty-output"
mount --bind "$root/empty-output" "$CHROMIUM_SRC/out"
(
  cd "$CHROMIUM_SRC"
  OUT_DIR=./out/./AegisAndroid DIST_DIR="$root/relative-bind-dist" bash "$scripts/package-android.sh"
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
mount -t tmpfs -o size=8m tmpfs "$CHROMIUM_ROOT/src/out"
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
    DIST_DIR="$root/$name-dist" bash "$scripts/package-android.sh"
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
printf '#!/bin/sh\\ntouch "$SYNC_WORKER_CALLED"\\nexit 1\\n' > "$root/sync-tools/gclient"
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
    echo 'SKIP: private mount namespace unavailable'
  fi
fi

printf 'PASS: Android package path and publish guards\n'
