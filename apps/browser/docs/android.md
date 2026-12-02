> **2026-11-24 · 安全更新源码候选**　桌面 `158.0.8127.89`、Android `158.0.8127.92`。包含官方 Variations 输入校验修复 CVE-2026-134401；未标注已被利用。原 Ver 7.5 (344) 产物仍对应旧内核及原构建提交，不作为本候选验收。新版本编译、三平台签名和实机升级验收尚未完成；下次真实编译前递增产品构建号。

> **2026-11-21 · Chromium 158 原生回归候选**　准备 Ver 7.5 (344)，桌面 `158.0.8127.37`、Android `158.0.8127.42`。保留原补丁前缀，当前桌面542项、Android359项。修复预取工厂、Agent导航和原生测试前提，并保留升级前的Aegis菜单统计编号。补丁回放不代替原生验收，最终本地构建、回归、独立复查与CI仍须完成；Android本轮仅验证源码，Windows暂缓，未完成签名或发行。详见[验证记录](../../../docs/audit/upstream-158-2026-11-20.zh-CN.md)。

> **2026-11-14**：本轮Android源码为正式 Stable `157.0.8103.78`，桌面为 `157.0.8103.79`；使用独立335项补丁，含310产品版本准备。原主线新增账户、本地核心及诊断功能按既定Mac平台设计验证，不宣称Android已实现。APK、原签名及真机验收仍待完成。

[**English**](./android.md) | [简体中文](./android.zh-CN.md) | [繁體中文](./android.zh-TW.md)

# Android status: No-Go

Android 当前的 Chromium 版本与提交记录在[平台版本文件](../ci-pins/android.json)。

This document covers the Android browser target only. iOS and a WebView wrapper are outside the current product scope.

## Current evidence boundary

- 2026-11-11 Android 源码候选为正式 Stable `157.0.8103.50`，桌面为 `157.0.8103.51`。334 个 Android 补丁已独立回放通过；APK 构建、原签名和真实设备验收仍未完成。
- 2026-11-07 Android 正式 Stable 为 `157.0.8103.46`，桌面为 `157.0.8103.39`。Android 独立回放通过 328 个 Chromium 补丁和 3 个 V8 补丁。APK 构建、发行签名和实机验收待完成。
- 2026-11-01 Android 源码候选使用正式 Stable `156.0.8078.79`；桌面为 `156.0.8078.80`。Android 保留独立 pin 与补丁目录，325 个 Chromium 和 3 个 V8 补丁回放通过。尚未编译 APK、签名或实机验收；真实构建前递增产品版本，不能使用历史产物冒充本版本验收。
- The reserved application ID is `com.gcsa.aegis`; reservation does not establish a valid package or Play identity.
- The 2026-10-09 source candidate is Ver 2.2 (144), versionCode `2002000144`, with 276 Chromium patches and 3 V8 patches. Full Chromium replay passed; its tree differs from the verified desktop source only in official `chrome/VERSION`. This preserves the shared Agent fixes and desktop-only gesture guards; it does not enable desktop gestures on Android. APK build, signing, package identity and physical-device acceptance remain pending.
- There is no current identity-bound APK or AAB. A historical file such as `$HOME/Desktop/GCSA-aegis.apk` cannot be mapped to the current source and is not an RC.
- v2 source resolves the public page behind the full-page Agent tab and binds current-page tasks to that document. Page capture, redaction, navigation invalidation, and results still require physical-device acceptance.
- v2 source places the process-wide remote-debugging latch in front of Android DevTools HTTP/socket startup, including deferred startup. Once an Incognito Profile trips the latch, pending and later starts are rejected for the rest of the process; physical-device validation remains open.

Android remains **No-Go** until a current-source build and device acceptance are complete.

## Supported build environment

Chromium Android clients cannot be built directly on macOS or Windows. This project requires a dedicated Linux checkout using the pinned **x86-64 toolchain** with:

- at least 200 GB of available disk space;
- enough memory for a Chromium build;
- the pinned Chromium base and exact patch inputs; and
- no reuse of the macOS checkout as an Android build tree.

During development, the `aegis-android-linux-arm64` runner executes the Linux x64 tools through QEMU. The same pins and checks apply on a native x64 host after cutover.

## Future build entry point

Prepare the dedicated checkout at the Android pin and verify the installed tools using the
procedure below. Product APK packaging is pending the Android-specific identity and compiler
integration in fork PR #444. The existing standalone packaging command reads the desktop
Chromium version and patch series.

Expected candidate paths, which **do not currently exist as accepted outputs**, are:

- `$CHROMIUM_ROOT/src/out/AegisAndroid/apks/ChromePublic.apk`
- `apps/browser/dist/GCSA-aegis.apk`
- application ID: `com.gcsa.aegis`
- launcher name: `GCSA-aegis`

An AAB path and Play signing identity must be defined and verified before store work.

## Acceptance criteria

1. In a clean Linux checkout using x64 tools, replay the Chromium and V8 series from the independent Android pin, then verify the complete source tree and product version.
2. Build successfully and create a manifest that binds the repository commit, Chromium commit, both patch-series identities, GN arguments, and APK/AAB SHA-256.
3. Verify final package ID, version, launcher name, icons, permissions, native libraries, and signing structure.
4. 在专用实机保留旧版资料，以原包名和签名安装升级包，核对资料兼容、正常网页、`chrome://aegis`与核心保护。首次安装另用隔离设备验证，不通过卸载旧版规避升级兼容问题。
5. Verify page capture, document binding, redaction, confirmation, navigation invalidation, and result handling on device.
6. Run startup, background/foreground, crash, storage, update, and network acceptance without residual processes or unexplained outbound traffic, and verify that delayed DevTools startup cannot bypass the Incognito process latch.
7. Treat a passing internal candidate as separate from Play publication readiness.

## Play Store boundary

See [Play Store readiness](./play-store.md). The project currently has no production upload key, Play Console application, uploaded artifact, or approved Data Safety declaration.

## Deliberately out of scope

- iOS or a WebView shell
- CDP as an Android product feature
- a local model sidecar as an Android promise
- building Android in the existing macOS checkout

Related public documents: [Browser README](../README.md) and [fork architecture](./fork-architecture.md).

### Verify CIPD tool payloads

Start in the product Git checkout on Linux, using x64 depot_tools and Python in either native
x64 userspace or the ARM64 runner's QEMU x64 environment. Set `CHROMIUM_ROOT` to an absolute,
site path on the build volume. Run the preparation and the applicable site steps in the same Bash session.
Use a dedicated product checkout owned by the build account and keep it exclusive for this job.
The recipe reads the selected commit directly and runs its scripts from a new private tree.
The available profiles are `apk`, `internal` (including instrumentation) and `aab` (including bundletool).
On an ARM64 host, the depot_tools CIPD wrapper may select the native client. For the QEMU job,
set `CUSTOM_CIPD_CLIENT` to the provisioned Linux x64 client whose SHA-256 matches the
`linux-amd64` entry in the selected depot_tools `cipd_client_version.digests`.

```bash
set -euo pipefail
export DEPOT_TOOLS_UPDATE=0 PYTHONDONTWRITEBYTECODE=1
# Use the checkout's own index, object database and worktree. Preserve protected Git configuration.
local_git_vars=$(git rev-parse --local-env-vars)
for name in $local_git_vars; do
  case "$name" in GIT_CONFIG_COUNT|GIT_CONFIG_PARAMETERS) continue ;; esac
  unset "$name"
done
unset GIT_NAMESPACE
export GIT_NO_REPLACE_OBJECTS=1
export CHROMIUM_ROOT="${CHROMIUM_ROOT:?set the absolute path for the Android gclient site}"
[[ "$CHROMIUM_ROOT" = /* ]]
[[ "$(uname -s)" = Linux ]]
DEPOT_TOOLS_DIR=$(cd -- "${DEPOT_TOOLS_DIR:-$(dirname "$(command -v gclient)")}" && pwd -P)
export DEPOT_TOOLS_DIR PATH="$DEPOT_TOOLS_DIR:$PATH"
[[ -x "$DEPOT_TOOLS_DIR/gclient" && -x "$DEPOT_TOOLS_DIR/cipd" ]]
[[ "$("$DEPOT_TOOLS_DIR/vpython3" "$DEPOT_TOOLS_DIR/detect_host_arch.py")" = x64 ]]
"$DEPOT_TOOLS_DIR/cipd" version | grep -Fx 'CIPD package name: infra/tools/cipd/linux-amd64'
cd "$(git rev-parse --show-toplevel)"
product_head=$(git --no-replace-objects rev-parse --verify 'HEAD^{commit}')
# Check the bootstrap helper before loading it in an isolated Python interpreter.
helper=apps/browser/scripts/ci/android_cipd.py
[[ -f "$helper" && ! -L "$helper" ]]
[[ "$(git hash-object --no-filters -- "$helper")" = "$(git rev-parse "$product_head:$helper")" ]]

# Create the private job directory under a verified, executable build volume.
job=$(python3 -ISB -c 'from pathlib import Path
from runpy import run_path
import sys, tempfile
verify_parent = run_path("apps/browser/scripts/ci/android_cipd.py")["trusted_build_directory"]
parent = verify_parent(Path(sys.argv[1]))
print(tempfile.mkdtemp(prefix="aegis-android.", dir=parent))' "${ANDROID_JOB_TMPDIR:-${TMPDIR:-/tmp}}")
export TMPDIR="$job" PYTHONPYCACHEPREFIX="$job/pycache"
mkdir -m 700 -- "$PYTHONPYCACHEPREFIX"
# Apply the hook policy to Git children of gclient and git am as well.
mkdir -m 500 -- "$job/empty-hooks"
config_index=${GIT_CONFIG_COUNT:-0}
export "GIT_CONFIG_KEY_$config_index=core.hooksPath" "GIT_CONFIG_VALUE_$config_index=$job/empty-hooks"
export GIT_CONFIG_COUNT=$((config_index + 1))
[[ "$(git config --get core.hooksPath)" = "$job/empty-hooks" ]]
unset PYTHONPATH PYTHONHOME
export PYTHONNOUSERSITE=1
# Use raw blobs so checkout filters, ignored Python modules and local patches cannot enter the snapshot.
product="$job/product"
mkdir -- "$product"
git ls-tree -rz "$product_head" -- apps/browser |
  while IFS= read -r -d '' record; do
    read -r mode type oid <<<"${record%%$'\t'*}"
    file=${record#*$'\t'}
    [[ "$type" = blob && ( "$mode" = 100644 || "$mode" = 100755 ) ]]
    mkdir -p -- "$product/${file%/*}"
    git cat-file blob "$oid" >"$product/$file"
    chmod "${mode#100}" "$product/$file"
  done
cd -- "$product"
printf '%s\n' "$product_head" >"$job/product-head"
android_pin=$(python3 -B -c 'import json; print(json.load(open("apps/browser/ci-pins/android.json"))["commit"])')
printf '%s\n' "$android_pin" >"$job/android-pin"
patch_dir="$PWD/apps/browser/patches-android"
```

For a **new site**, reserve a private directory and write its initial configuration.

```bash
CHROMIUM_ROOT=$(python3 -ISB -c 'from pathlib import Path
from runpy import run_path
import sys
requested = Path(sys.argv[1])
verify_parent = run_path("apps/browser/scripts/ci/android_cipd.py")["trusted_build_directory"]
site = verify_parent(requested.parent) / requested.name
site.mkdir(mode=0o700)
print(site)' "$CHROMIUM_ROOT")
(
  umask 077
  cat >"$CHROMIUM_ROOT/.gclient" <<'GCLIENT'
solutions = [{"name": "src", "url": "https://chromium.googlesource.com/chromium/src.git",
              "managed": True, "custom_deps": {}, "custom_vars": {}}]
target_os = ["android"]
GCLIENT
)
```

For an **existing site**, keep the runner's configuration and check DEPS against the site's current commit under its
exclusive lock. Restore the single known gperf substitution before moving to the requested pin.
The sync fetches the requested commit and verifies its DEPS even when the old checkout is shallow.

```bash
CHROMIUM_ROOT=$(python3 -ISB -c 'from pathlib import Path
from runpy import run_path
import os, sys
verify_site = run_path("apps/browser/scripts/ci/android_cipd.py")["trusted_build_directory"]
site = verify_site(Path(sys.argv[1]))
entry = site.stat()
if entry.st_uid != os.geteuid() or entry.st_mode & 0o022:
    sys.exit("Use a site owned by the sync account with exclusive write access")
print(site)' "$CHROMIUM_ROOT")
```

For **either site**, run configuration, migration, sync and replay in one Bash subshell.
The configuration helper inherits the exclusive site lock on descriptor 8 after the checkout passes preflight.
For each existing Chromium or V8 checkout, fetch a missing revision by its exact hash at depth one.
Use detached checkouts to preserve local branch refs. Verified sync accepts data-only
configuration for one official Chromium solution. Supply a dedicated site if an existing
site needs custom code, dependency sources, hooks or variable overrides. Use Android targets
with Linux x64 host dependencies. The sync account must own the site and its configuration
with exclusive write access. The configuration retains the reviewed optional exclusions.
The procedure advances a clean, detached unmanaged Chromium checkout to the pin.

```bash
(
  source apps/browser/scripts/common.sh
  lock_chromium_cipd_site || exit 1
  fetch_missing_pin() {
    if ! GIT_NO_LAZY_FETCH=1 git -C "$1" cat-file -e "$2^{commit}" 2>/dev/null; then
      git -C "$1" fetch --depth=1 --no-tags --no-recurse-submodules "$3" "$2"
      git -C "$1" cat-file -e "$2^{commit}"
    fi
  }
  src="$CHROMIUM_ROOT/src"
  if [[ -e "$src" || -L "$src" ]]; then
    [[ -d "$src" && ! -L "$src" && "$(git -C "$src" rev-parse --show-toplevel)" = "$src" ]]
    current_head=$(git -C "$src" rev-parse --verify HEAD)
    expected=$(git -C "$src" rev-parse "$current_head:DEPS")
    [[ "$(git -C "$src" rev-parse :DEPS)" = "$expected" ]]
    [[ -f "$src/DEPS" && ! -L "$src/DEPS" ]]
    actual=$(git -C "$src" hash-object --no-filters DEPS)
    if [[ "$actual" != "$expected" ]]; then
      legacy=$(git -C "$src" cat-file blob "$expected" |
        python3 -ISB -c 'import sys; sys.stdout.buffer.write(sys.stdin.buffer.read().replace(
          b"infra/3pp/tools/gperf/${{platform}}", b"infra/3pp/tools/gperf/linux-amd64", 1))' |
        git -C "$src" hash-object --stdin)
      [[ "$actual" = "$legacy" ]]
    fi
    repositories=("$src")
    if [[ -e "$src/v8" || -L "$src/v8" ]]; then
      [[ -d "$src/v8" && ! -L "$src/v8" ]]
      entries=$(find "$src/v8" -mindepth 1 -maxdepth 1 -printf x -quit)
      if [[ -n "$entries" ]]; then repositories+=("$src/v8"); fi
    fi
    for repository in "${repositories[@]}"; do
      [[ -d "$repository" && ! -L "$repository" && "$(git -C "$repository" rev-parse --show-toplevel)" = "$repository" ]]
      if git -C "$repository" symbolic-ref -q HEAD; then
        echo "Use a detached checkout for Android sync: $repository" >&2
        exit 1
      else
        [[ "$?" = 1 ]]
      fi
    done
    for repository in "${repositories[@]}"; do
      # A previous ARM runner may have hidden only Chromium's known gperf DEPS edit.
      git -C "$repository" -c core.quotePath=true ls-files -v |
        LC_ALL=C awk -v src="$src" -v repo="$repository" '$1 != "H" && !(repo == src && $0 == "S DEPS") {
            print "Unexpected Git index entry: " $0 > "/dev/stderr"; bad=1
        } END { exit bad }'
      paths=(.)
      if [[ "$repository" = "$src" ]]; then paths+=(':(exclude,top)DEPS'); fi
      dirty=$(git -C "$repository" status --porcelain --ignore-submodules=all -- "${paths[@]}")
      [[ -z "$dirty" ]]
    done
  fi
  bash apps/browser/scripts/enable-android-gclient.sh --verified-sync
  if [[ -d "$src" ]]; then
    git -C "$src" update-index --no-skip-worktree -- DEPS
    if [[ "$actual" != "$expected" ]]; then
      git -C "$src" restore --source="$current_head" --worktree -- DEPS
      [[ "$(git -C "$src" hash-object --no-filters DEPS)" = "$expected" ]]
    fi
    fetch_missing_pin "$src" "$android_pin" https://chromium.googlesource.com/chromium/src.git
    if (( ${#repositories[@]} == 2 )); then
      v8_pin=$(git -C "$src" rev-parse "$android_pin:v8")
      fetch_missing_pin "$src/v8" "$v8_pin" https://chromium.googlesource.com/v8/v8.git
    fi
    # An unmanaged solution leaves the top-level checkout in place during sync.
    git -C "$src" checkout --detach --no-recurse-submodules "$android_pin"
    [[ "$(git -C "$src" rev-parse HEAD)" = "$android_pin" ]]
  fi
  (
    cd "$CHROMIUM_ROOT"
    "$DEPOT_TOOLS_DIR/gclient" sync --gclientfile=.gclient --nohooks --noprehooks --no-history --revision "src@$android_pin"
    [[ "$(git -C src rev-parse HEAD)" = "$android_pin" ]]
    [[ -d src/v8 && ! -L src/v8 && "$(git -C src/v8 rev-parse --show-toplevel)" = "$CHROMIUM_ROOT/src/v8" ]]
    [[ "$(git -C src/v8 rev-parse HEAD)" = "$(git -C src rev-parse "$android_pin:v8")" ]]
    for repository in src src/v8; do
      if git -C "$repository" symbolic-ref -q HEAD; then
        echo "Patch replay requires detached HEAD: $repository" >&2
        exit 1
      else
        [[ "$?" = 1 ]]
      fi
    done
    [[ "$(git -C src hash-object --no-filters DEPS)" = "$(git -C src rev-parse "$android_pin:DEPS")" ]]
  )
  GIT_COMMITTER_NAME='Aegis Android Build' GIT_COMMITTER_EMAIL='android-build@example.invalid' \
    AEGIS_COMMIT_FILE="$job/android-pin" AEGIS_PATCH_DIR="$patch_dir" \
    AEGIS_SERIES_FILE="$patch_dir/series" AEGIS_V8_PATCH_DIR="$patch_dir/v8" \
    AEGIS_V8_SERIES_FILE="$patch_dir/v8/series" bash apps/browser/scripts/apply-patches.sh
  flock --shared 8
  python3 -B apps/browser/scripts/verify-build-source.py --source "$CHROMIUM_ROOT/src" --platform android >"$job/source.json"
  source_head=$(python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))["sourceHead"])' "$job/source.json")
  v8_tree=$(python3 -B -c 'import json, sys; print(json.load(open(sys.argv[1]))["v8Tree"])' "$job/source.json")
  python3 -B apps/browser/scripts/ci/android_cipd.py --v8-tree "$v8_tree" --source "$CHROMIUM_ROOT/src" \
    --chromium-commit "$android_pin" --source-head "$source_head" \
    --snapshot-parent "$job" --profile apk >"$job/receipt.json"
)
```

This source and CIPD verification sync suppresses pre-DEPS and post-sync hooks. A build that
needs hooks runs its reviewed Chromium hooks after source and tool verification, with the
verified tools mounted at the corresponding Chromium paths. The build consumer owns that step.

Keep the lock file in place between runs. If sync and verification use separate accounts, provision
write access for the sync account and read access for the verifier. When the two accounts differ,
authorize the exact Chromium and V8 checkout paths with Git's `safe.directory` settings for the
verification job. Use absolute paths in a job-local `GIT_CONFIG_GLOBAL` file or `GIT_CONFIG_COUNT`
entries. The CIPD verifier carries the matching Chromium path into its isolated Git queries.
Use gclient's copy-mode installation and keep the depot_tools CIPD client on PATH.
For a mounted solution, pass its actual directory as `--source` and the original gclient installation root
as `--site-root`. The verifier reads package registration at the installation root and payload files at the mount.
Keep bytecode writes disabled during the build and the post-build check so Python leaves the verified installation intact.
For online verification, put `CIPD_CACHE_DIR` on a volume with space for the packages. The verifier stages each archive in the protected job directory.
The verifier opens one reference archive at a time. For offline verification, pass `--archives DIR`
with the same archives named `<instance-id>.cipd` and the original `resolved-versions.txt`
produced by CIPD for the tool set. The verifier checks the resolution file against the product pin
and matches the selected tags to their instances. Online verification fetches each package by its DEPS selector.
Independent tool checks omit `--v8-tree` and receive a `tool-inventory` receipt.
APK and AAB producers require a `build-inputs` receipt for the same Chromium commit,
patched source HEAD, verified V8 tree, profile and tool digest. The receipt binds those
fields in `buildInputsSha256`. The receipt names a private directory in `toolRoot`. Its paths start with `src/` and match the
gclient package layout. From the Linux x64 userspace used for setup, run the two private
executables by absolute path to check that the job volume supports execution:

```bash
tool_root=$(python3 -B -c 'import json, sys; print(json.load(open(sys.argv[1]))["toolRoot"])' "$job/receipt.json")
"$tool_root/src/buildtools/linux64/gn" --version
"$tool_root/src/third_party/ninja/ninja" --version
```

Keep the receipt with its job directory until the last consumer exits. A compiler consumer
must mount every package in the receipt read-only at its Chromium path for GN, Ninja and
their subprocesses, and retain that view for post-build checks. The Android producer in
fork PR #444 owns this integration, the Android source identity and the APK digest.

When bumping Chromium, read the Linux x64 package names and versions from that commit's DEPS.
Prepare an ensure file with `$VerifiedPlatform linux-amd64`, `$ResolvedVersions resolved-versions.txt`,
and one `@Subdir` group per tool directory containing its package names and DEPS selectors.
Run `cipd ensure-file-resolve -ensure-file tools.ensure` in that directory, retain the resulting
`resolved-versions.txt` with the offline archives, copy it to `apps/browser/ci-pins/android-cipd-linux-amd64.versions`, and record its SHA-256 in
`resolvedVersionsSha256`. The Android platform gate compares this committed CIPD record with the selected pins.
Record the resolved instance IDs in
`apps/browser/ci-pins/android-cipd-linux-amd64.json`, and update its Chromium commit and DEPS blob
together. The build inputs in `apps/browser/config/android-cipd-build-inputs.json` define the required
package names independently. Update that file when a build input is added, removed or renamed.
On Linux the verifier takes a shared lock on the gclient site while the repository sync script takes
an exclusive lock. Run them in sequence on the same site. Run the verifier on the new package set before using its receipt.
