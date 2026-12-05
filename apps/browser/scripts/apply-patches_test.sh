#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SCRIPT_UNDER_TEST="$SCRIPT_DIR/apply-patches.sh"

fail() {
  printf 'FAIL: %s\n' "$1" >&2
  exit 1
}

assert_eq() {
  local expected="$1"
  local actual="$2"
  local label="$3"
  if [[ "$actual" != "$expected" ]]; then
    printf 'FAIL: %s（实际=%s，预期=%s）\n' \
      "$label" "$actual" "$expected" >&2
    exit 1
  fi
}

assert_contains() {
  local value="$1"
  local expected="$2"
  local label="$3"
  if [[ "$value" != *"$expected"* ]]; then
    printf 'FAIL: %s（未找到=%s）\n' "$label" "$expected" >&2
    exit 1
  fi
}

configure_repo() {
  local repo="$1"
  git -C "$repo" config user.name AegisFixture
  git -C "$repo" config user.email aegis-fixture@localhost
}

run_apply() {
  local chromium_root="$1"
  local patch_dir="$2"
  local series_file="$3"
  local base_file="$4"
  shift 4
  CHROMIUM_ROOT="$chromium_root" \
    AEGIS_PATCH_DIR="$patch_dir" \
    AEGIS_SERIES_FILE="$series_file" \
    AEGIS_COMMIT_FILE="$base_file" \
    bash "$SCRIPT_UNDER_TEST" "$@"
}

fixture_root="$(mktemp -d "${TMPDIR:-/tmp}/aegis-apply-patches-test.XXXXXX")"
trap 'rm -rf "$fixture_root"' EXIT

# 成功场景：format-patch 必须通过 git am 形成一个真实提交。
success_chromium_root="$fixture_root/success/chromium"
success_src="$success_chromium_root/src"
success_patch_dir="$fixture_root/success/patches"
success_series="$success_patch_dir/series"
success_base_file="$fixture_root/success/CHROMIUM_COMMIT"
mkdir -p "$success_src" "$success_patch_dir"
git -C "$success_src" init -q
configure_repo "$success_src"

printf 'base\n' > "$success_src/state.txt"
git -C "$success_src" add state.txt
git -C "$success_src" commit -q -m base
success_base_sha="$(git -C "$success_src" rev-parse HEAD)"

printf 'patched\n' > "$success_src/state.txt"
git -C "$success_src" commit -qam 'fixture patch'
git -C "$success_src" format-patch --stdout -1 HEAD \
  > "$success_patch_dir/0001-fixture.patch"
git -C "$success_src" reset -q --hard "$success_base_sha"
printf '%s\n' "$success_base_sha" > "$success_base_file"
printf '%s\n' '0001-fixture.patch' > "$success_series"

for bad in --andriod --unknown ''; do
  if option_output="$(run_apply "$success_chromium_root" "$success_patch_dir" \
    "$success_series" "$success_base_file" "$bad" 2>&1)"; then
    fail "未知选项不能应用桌面补丁"
  fi
  assert_contains "$option_output" 'Usage: apply-patches.sh' "未知选项诊断"
done
if option_output="$(run_apply "$success_chromium_root" "$success_patch_dir" \
  "$success_series" "$success_base_file" --android extra 2>&1)"; then
  fail "Android 补丁命令不能接收额外参数"
fi
assert_contains "$option_output" 'Usage: apply-patches.sh' "额外参数诊断"
assert_eq "$success_base_sha" "$(git -C "$success_src" rev-parse HEAD)" \
  "无效参数不能移动 HEAD"
assert_eq '' "$(git -C "$success_src" status --porcelain)" \
  "无效参数不能修改 checkout"

run_apply "$success_chromium_root" "$success_patch_dir" \
  "$success_series" "$success_base_file" >/dev/null
assert_eq 1 \
  "$(git -C "$success_src" rev-list --count "$success_base_sha"..HEAD)" \
  "成功应用必须新增一个提交"
assert_eq 'fixture patch' \
  "$(git -C "$success_src" show -s --format=%s HEAD)" \
  "git am 必须保留补丁提交信息"
assert_eq 'patched' "$(tr -d '\n' < "$success_src/state.txt")" \
  "成功应用后的内容"
assert_eq '' "$(git -C "$success_src" status --porcelain)" \
  "成功应用后 checkout 必须干净"

# 脏树场景：未跟踪文件也必须被拒绝，且不能改变 HEAD。
git -C "$success_src" reset -q --hard "$success_base_sha"
printf 'do not touch\n' > "$success_src/untracked.txt"
if dirty_output="$(run_apply "$success_chromium_root" "$success_patch_dir" \
  "$success_series" "$success_base_file" 2>&1)"; then
  fail "存在未跟踪文件时不应应用补丁"
fi
assert_contains "$dirty_output" 'must be clean' "脏树拒绝原因"
assert_eq "$success_base_sha" "$(git -C "$success_src" rev-parse HEAD)" \
  "脏树拒绝不能移动 HEAD"
[[ -f "$success_src/untracked.txt" ]] || fail "脏树拒绝不能删除用户文件"
rm -f "$success_src/untracked.txt"

# 非 base 场景：即使 checkout 干净，也必须精确拒绝其他 HEAD。
git -C "$success_src" commit -q --allow-empty -m 'not pinned base'
wrong_head_sha="$(git -C "$success_src" rev-parse HEAD)"
if head_output="$(run_apply "$success_chromium_root" "$success_patch_dir" \
  "$success_series" "$success_base_file" 2>&1)"; then
  fail "非固定 base HEAD 不应应用补丁"
fi
assert_contains "$head_output" 'HEAD must equal pinned base' \
  "非 base HEAD 拒绝原因"
assert_eq "$wrong_head_sha" "$(git -C "$success_src" rev-parse HEAD)" \
  "非 base 拒绝不能移动 HEAD"
assert_eq '' "$(git -C "$success_src" status --porcelain)" \
  "非 base 拒绝不能污染 checkout"

# 冲突场景：git am 失败后必须保留 rebase-apply 和冲突索引。
conflict_chromium_root="$fixture_root/conflict/chromium"
conflict_src="$conflict_chromium_root/src"
conflict_patch_dir="$fixture_root/conflict/patches"
conflict_series="$conflict_patch_dir/series"
conflict_base_file="$fixture_root/conflict/CHROMIUM_COMMIT"
mkdir -p "$conflict_src" "$conflict_patch_dir"
git -C "$conflict_src" init -q
configure_repo "$conflict_src"

printf 'common\n' > "$conflict_src/state.txt"
git -C "$conflict_src" add state.txt
git -C "$conflict_src" commit -q -m ancestor
ancestor_sha="$(git -C "$conflict_src" rev-parse HEAD)"

git -C "$conflict_src" checkout -q -b patch-source
printf 'patch side\n' > "$conflict_src/state.txt"
git -C "$conflict_src" commit -qam 'conflicting patch'
git -C "$conflict_src" format-patch --stdout -1 HEAD \
  > "$conflict_patch_dir/0001-conflict.patch"

git -C "$conflict_src" checkout -q -b pinned-target "$ancestor_sha"
printf 'target side\n' > "$conflict_src/state.txt"
git -C "$conflict_src" commit -qam 'pinned target'
conflict_base_sha="$(git -C "$conflict_src" rev-parse HEAD)"
printf '%s\n' "$conflict_base_sha" > "$conflict_base_file"
printf '%s\n' '0001-conflict.patch' > "$conflict_series"

if conflict_output="$(run_apply "$conflict_chromium_root" \
  "$conflict_patch_dir" "$conflict_series" "$conflict_base_file" 2>&1)"; then
  fail "三方冲突必须让补丁工作流失败"
fi
assert_contains "$conflict_output" 'git am state preserved' \
  "冲突失败必须说明保留现场"
assert_eq "$conflict_base_sha" "$(git -C "$conflict_src" rev-parse HEAD)" \
  "冲突失败不能自动移动或重置 HEAD"
am_state="$(git -C "$conflict_src" rev-parse --absolute-git-dir)/rebase-apply"
[[ -d "$am_state" ]] || fail "冲突失败后必须保留 rebase-apply"
[[ -n "$(git -C "$conflict_src" ls-files -u)" ]] || \
  fail "冲突失败后必须保留冲突索引"

# 嵌套 V8 场景：顶层与 V8 必须从各自固定 base 独立重放并保持干净。
nested_chromium_root="$fixture_root/nested/chromium"
nested_src="$nested_chromium_root/src"
nested_v8="$nested_src/v8"
nested_patch_dir="$fixture_root/nested/patches"
nested_v8_patch_dir="$nested_patch_dir/v8"
nested_base_file="$fixture_root/nested/CHROMIUM_COMMIT"
mkdir -p "$nested_v8" "$nested_v8_patch_dir"
git -C "$nested_src" init -q
git -C "$nested_v8" init -q
configure_repo "$nested_src"
configure_repo "$nested_v8"

printf 'v8 base\n' > "$nested_v8/v8-state.txt"
git -C "$nested_v8" add v8-state.txt
git -C "$nested_v8" commit -q -m 'v8 base'
nested_v8_base="$(git -C "$nested_v8" rev-parse HEAD)"
printf 'root base\n' > "$nested_src/root-state.txt"
git -C "$nested_src" add root-state.txt v8
git -C "$nested_src" commit -q -m 'root base with v8 gitlink'
git -C "$nested_src" config diff.ignoreSubmodules dirty
nested_base_sha="$(git -C "$nested_src" rev-parse HEAD)"
printf '%s\n' "$nested_base_sha" > "$nested_base_file"

printf 'root patched\n' > "$nested_src/root-state.txt"
git -C "$nested_src" commit -qam 'root fixture patch'
git -C "$nested_src" format-patch --stdout -1 HEAD > \
  "$nested_patch_dir/0001-root-fixture.patch"
git -C "$nested_src" reset -q --hard "$nested_base_sha"
printf '%s\n' '0001-root-fixture.patch' > "$nested_patch_dir/series"

printf 'v8 patched\n' > "$nested_v8/v8-state.txt"
git -C "$nested_v8" commit -qam 'v8 fixture patch'
git -C "$nested_v8" format-patch --stdout -1 HEAD > \
  "$nested_v8_patch_dir/0001-v8-fixture.patch"
git -C "$nested_v8" reset -q --hard "$nested_v8_base"
printf '%s\n' '0001-v8-fixture.patch' > "$nested_v8_patch_dir/series"

# A foreign V8 checkout can be clean and have the expected gitlink. It
# must be rejected before either the Chromium or the V8 commit changes.
foreign_v8="$fixture_root/other-site/src/v8"
mkdir -p "$(dirname "$foreign_v8")"
git clone -q "$nested_v8" "$foreign_v8"
configure_repo "$foreign_v8"
mv "$nested_v8" "$nested_chromium_root/original-v8"
ln -s "$foreign_v8" "$nested_v8"
if run_apply "$nested_chromium_root" "$nested_patch_dir" "$nested_patch_dir/series" "$nested_base_file" \
    > "$fixture_root/redirected-v8.log" 2>&1; then
  echo 'Foreign V8 symlink accepted for patching' >&2
  exit 1
fi
assert_eq "$nested_base_sha" "$(git -C "$nested_src" rev-parse HEAD)" "Chromium changed before V8 ownership passed"
assert_eq "$nested_v8_base" "$(git -C "$foreign_v8" rev-parse HEAD)" "Foreign V8 changed"
unlink "$nested_v8"
mv "$nested_chromium_root/original-v8" "$nested_v8"
if [[ "$(uname -s)" == Linux ]] && command -v unshare >/dev/null && unshare --mount --propagation private true 2>/dev/null; then
  unshare --mount --propagation private bash -s -- "$SCRIPT_UNDER_TEST" "$nested_chromium_root" "$nested_patch_dir" \
    "$nested_base_file" "$foreign_v8" "$fixture_root/bound-v8.log" <<'V8_MOUNT'
set -euo pipefail
mount --bind "$5" "$2/src/v8"
if CHROMIUM_ROOT="$2" AEGIS_PATCH_DIR="$3" AEGIS_SERIES_FILE="$3/series" AEGIS_COMMIT_FILE="$4" bash "$1" > "$6" 2>&1; then
  echo 'Foreign V8 bind accepted for patching' >&2
  exit 1
fi
grep -F 'V8 checkout' "$6"
umount "$2/src/v8"
mkdir -p "$2/src/chrome"
mount --bind "$5" "$2/src/chrome"
if CHROMIUM_ROOT="$2" bash "$(dirname "$1")/seed-webui-patch.sh" > "$6.chrome" 2>&1; then
  echo 'Foreign chrome bind accepted by the WebUI patch writer' >&2
  exit 1
fi
grep -F 'mounted from outside' "$6.chrome"
[[ ! -e "$5/browser" ]]
V8_MOUNT
  assert_eq "$nested_base_sha" "$(git -C "$nested_src" rev-parse HEAD)" "Chromium changed under a V8 bind"
  assert_eq "$nested_v8_base" "$(git -C "$foreign_v8" rev-parse HEAD)" "Bound V8 changed"
fi

run_apply "$nested_chromium_root" "$nested_patch_dir" \
  "$nested_patch_dir/series" "$nested_base_file" >/dev/null
assert_eq 1 \
  "$(git -C "$nested_src" rev-list --count "$nested_base_sha"..HEAD)" \
  "顶层嵌套 fixture 必须应用一个提交"
assert_eq 1 \
  "$(git -C "$nested_v8" rev-list --count "$nested_v8_base"..HEAD)" \
  "V8 嵌套 fixture 必须应用一个提交"
assert_eq 'root patched' "$(tr -d '\n' < "$nested_src/root-state.txt")" \
  "顶层嵌套 fixture 内容"
assert_eq 'v8 patched' "$(tr -d '\n' < "$nested_v8/v8-state.txt")" \
  "V8 嵌套 fixture 内容"
assert_eq '' "$(git -C "$nested_src" status --porcelain --ignore-submodules=all)" \
  "顶层嵌套 fixture 重放后必须干净"
assert_eq '' "$(git -C "$nested_v8" status --porcelain)" \
  "V8 嵌套 fixture 重放后必须干净"

android_browser="$fixture_root/product/apps/browser"
mkdir -p "$android_browser/scripts/ci" "$android_browser/ci-pins"
cp "$SCRIPT_DIR"/{apply-patches.sh,common.sh,build_processes.py} "$android_browser/scripts/"
cp "$SCRIPT_DIR/ci/android_cipd.py" "$android_browser/scripts/ci/"
cp -R "$nested_patch_dir" "$android_browser/patches-android"
printf '{"commit":"%s","patchDirectory":"patches-android"}\n' "$nested_base_sha" > "$android_browser/ci-pins/android.json"
git init -q "$fixture_root/product"
configure_repo "$fixture_root/product"
git -C "$fixture_root/product" add apps
git -C "$fixture_root/product" commit -qm 'Android producer inputs'
git -C "$nested_src" reset -q --hard "$nested_base_sha"
git -C "$nested_v8" reset -q --hard "$nested_v8_base"
mkdir "$nested_chromium_root/.aegis-ci-lock"
if android_output="$(CHROMIUM_ROOT="$nested_chromium_root" bash "$android_browser/scripts/apply-patches.sh" --android 2>&1)"; then
  fail "Android 补丁命令应遵守共享源码锁"
fi
assert_contains "$android_output" 'Another Chromium build or sync holds' "Android 补丁源码锁"
rmdir "$nested_chromium_root/.aegis-ci-lock"
android_v8_series="$android_browser/patches-android/v8/series"
mv "$android_v8_series" "$fixture_root/missing-v8-series"
git -C "$fixture_root/product" commit -qam 'Missing committed series fixture'
if android_output="$(CHROMIUM_ROOT="$nested_chromium_root" bash "$android_browser/scripts/apply-patches.sh" --android 2>&1)"; then
  fail "Android 补丁命令接受了缺失的 V8 序列"
fi
assert_contains "$android_output" 'requires populated Chromium and V8 series' "Android 补丁检查两套序列"
assert_eq "$nested_base_sha" "$(git -C "$nested_src" rev-parse HEAD)" "发现序列缺失前不能修改 Chromium"
mv "$fixture_root/missing-v8-series" "$android_v8_series"
git -C "$fixture_root/product" add apps
git -C "$fixture_root/product" commit -qm 'Restore committed V8 series'
printf 'local patch bytes must not be applied\n' > "$android_browser/patches-android/v8/0001-v8-fixture.patch"
printf '{}\n' > "$android_browser/ci-pins/android.json"
missing_chromium="$nested_src/missing-checkout"
mkdir -p "$missing_chromium/src"
git clone -q -- "$nested_v8" "$missing_chromium/src/v8"
printf '\n/missing-checkout/\n' >> "$nested_src/.git/info/exclude"
if android_output="$(CHROMIUM_ROOT="$missing_chromium" bash "$android_browser/scripts/apply-patches.sh" --android 2>&1)"; then
  fail "Android 补丁命令使用了父 Chromium 工作区"
fi
assert_contains "$android_output" 'real, independent Chromium checkout' "Android Chromium 仓库根目录保护"
assert_eq "$nested_base_sha" "$(git -C "$nested_src" rev-parse HEAD)" "拒绝借用父仓库前不能修改父 Chromium"
[[ ! -e "$missing_chromium/.aegis-ci-lock" ]] || fail "拒绝借用父仓库后未释放锁"
linked_v8="$fixture_root/nested/linked-v8"
mv "$nested_v8" "$linked_v8"
ln -s "$linked_v8" "$nested_v8"
if android_output="$(CHROMIUM_ROOT="$nested_chromium_root" bash "$android_browser/scripts/apply-patches.sh" --android 2>&1)"; then
  fail "Android 补丁命令接受了链接 V8"
fi
assert_contains "$android_output" 'real, independent V8 checkout' "Android V8 路径保护"
assert_eq "$nested_base_sha" "$(git -C "$nested_src" rev-parse HEAD)" "拒绝链接 V8 前不能修改 Chromium"
assert_eq "$nested_v8_base" "$(git -C "$linked_v8" rev-parse HEAD)" "拒绝链接 V8 前不能修改目标 V8"
unlink "$nested_v8"
mv "$linked_v8" "$nested_v8"
if [[ "$(uname -s)" == Linux ]]; then
  hook="$nested_src/.git/hooks/post-applypatch"
  cat > "$hook" <<'HOOK'
#!/bin/sh
echo "unexpected hook execution" >&2
exit 99
HOOK
  chmod +x "$hook"
  if hook_output="$(CHROMIUM_ROOT="$nested_chromium_root" bash "$android_browser/scripts/apply-patches.sh" --android 2>&1)"; then
    fail "Android patching accepted an executable Git hook"
  fi
  assert_contains "$hook_output" 'Executable Git hooks are not allowed' "Android Git hook 保护"
  assert_eq "$nested_base_sha" "$(git -C "$nested_src" rev-parse HEAD)" "拒绝可执行 hook 前不能修改 Chromium"
  [[ ! -e "$nested_chromium_root/.aegis-ci-lock" ]] || fail "拒绝可执行 hook 后未释放锁"
  rm "$hook"

  fake_git_dir="$fixture_root/fake-git"
  mkdir -p "$fake_git_dir"
  command -v git > "$fake_git_dir/real-git"
  cat > "$fake_git_dir/git" <<'PY'
#!/usr/bin/env python3
import os
from pathlib import Path
import subprocess
import sys

real_git = Path(__file__).with_name('real-git').read_text(encoding='utf-8').strip()
if 'am' not in sys.argv[1:]:
    os.execv(real_git, [real_git, *sys.argv[1:]])
rc = subprocess.call([real_git, *sys.argv[1:]])
subprocess.Popen(
    ['/bin/sh', '-c', 'sleep 0.2 && test -d "$CHROMIUM_ROOT/.aegis-ci-lock" && touch "$CHROMIUM_ROOT/hook-finished"; exit 23'],
    stdin=subprocess.DEVNULL,
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
)
raise SystemExit(rc)
PY
  chmod +x "$fake_git_dir/git"
  if PATH="$fake_git_dir:$PATH" CHROMIUM_ROOT="$nested_chromium_root" \
      bash "$android_browser/scripts/apply-patches.sh" --android >"$fixture_root/hook-replay.log" 2>&1; then
    fail "Android patching ignored a failed hook descendant"
  fi
  [[ -f "$nested_chromium_root/hook-finished" ]] || fail "Android patching released the lock before its hook finished"
  [[ ! -e "$nested_chromium_root/.aegis-ci-lock" ]] || fail "Android patching retained the lock after its hook finished"
  git -C "$nested_src" reset -q --hard "$nested_base_sha"
fi
for checkout in "$nested_src" "$nested_v8"; do
  git -C "$checkout" config --unset user.email
  git -C "$checkout" config --unset user.name
done
(
  cd "$fixture_root/nested"
  GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 EMAIL= CHROMIUM_ROOT=chromium AEGIS_PATCH_DIR=/should-not-use \
    bash "$android_browser/scripts/apply-patches.sh" --android >/dev/null
)
for checkout in "$nested_src" "$nested_v8"; do
  assert_eq 'aegis-ci@users.noreply.github.com' "$(git -C "$checkout" show -s --format=%ce)" "Android patch committer"
done
assert_eq 'root patched' "$(tr -d '\n' < "$nested_src/root-state.txt")" "Android Chromium 补丁序列"
assert_eq 'v8 patched' "$(tr -d '\n' < "$nested_v8/v8-state.txt")" "Android V8 补丁序列"
[[ ! -e "$nested_chromium_root/.aegis-ci-lock" ]] || fail "Android 补丁命令未释放锁"

printf 'PASS: apply-patches.sh fixture\n'
