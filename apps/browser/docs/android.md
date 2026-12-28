> **2026-11-24 · 安全更新源码候选**　桌面 `158.0.8127.89`、Android `158.0.8127.92`。包含官方 Variations 输入校验修复 CVE-2026-134401；未标注已被利用。原 Ver 7.5 (344) 产物仍对应旧内核及原构建提交，不作为本候选验收。新版本编译、三平台签名和实机升级验收尚未完成；下次真实编译前递增产品构建号。

> **2026-11-21 · Chromium 158 原生回归候选**　准备 Ver 7.5 (344)，桌面 `158.0.8127.37`、Android `158.0.8127.42`。保留原补丁前缀，当前桌面542项、Android359项。修复预取工厂、Agent导航和原生测试前提，并保留升级前的Aegis菜单统计编号。补丁回放不代替原生验收，最终本地构建、回归、独立复查与CI仍须完成；Android本轮仅验证源码，Windows暂缓，未完成签名或发行。详见[验证记录](../../../docs/audit/upstream-158-2026-11-20.zh-CN.md)。

> **2026-11-14**：本轮Android源码为正式 Stable `157.0.8103.78`，桌面为 `157.0.8103.79`；使用独立335项补丁，含310产品版本准备。原主线新增账户、本地核心及诊断功能按既定Mac平台设计验证，不宣称Android已实现。APK、原签名及真机验收仍待完成。

[**English**](./android.md) | [简体中文](./android.zh-CN.md) | [繁體中文](./android.zh-TW.md)

# Android status: No-Go

Android 当前的 Chromium 版本与提交记录在[平台版本文件](../ci-pins/android.json)。

This document covers the Android browser target only. iOS and a WebView wrapper are outside the current product scope.

## Current evidence boundary

PR #486 installs the isolation and verification foundation. Before the production cutover in #444, the trusted single-account runner builds the APK and candidate in its existing checkout and compiles the Actions and operator-VM AABs from that checkout. The site, checkout, lock and coordination must agree with the actual account and physical mount view. The candidate keeps the existing counter in its output directory. Ordinary APK packages record the Android pin and patch lineage as a diagnostic identity. Registered split-account sites require complete authentication even during this transition.

- 2026-11-11 Android 源码候选为正式 Stable `157.0.8103.50`，桌面为 `157.0.8103.51`。334 个 Android 补丁已独立回放通过；APK 构建、原签名和真实设备验收仍未完成。
- 2026-11-07 Android 正式 Stable 为 `157.0.8103.46`，桌面为 `157.0.8103.39`。Android 独立回放通过 328 个 Chromium 补丁和 3 个 V8 补丁。APK 构建、发行签名和实机验收待完成。
- 2026-11-01 Android 源码候选使用正式 Stable `156.0.8078.79`；桌面为 `156.0.8078.80`。Android 保留独立 pin 与补丁目录，325 个 Chromium 和 3 个 V8 补丁回放通过。尚未编译 APK、签名或实机验收；真实构建前递增产品版本，不能使用历史产物冒充本版本验收。
- The reserved application ID is `com.gcsa.aegis`; reservation does not establish a valid package or Play identity.
- The 2026-10-09 source candidate is Ver 2.2 (144), versionCode `2002000144`, with 276 Chromium patches and 3 V8 patches. Full Chromium replay passed; its tree differs from the verified desktop source only in official `chrome/VERSION`. This preserves the shared Agent fixes and desktop-only gesture guards; it does not enable desktop gestures on Android. APK build, signing, package identity and physical-device acceptance remain pending.
- There is no current identity-bound APK or AAB. A historical file such as `$HOME/Desktop/GCSA-aegis.apk` cannot be mapped to the current source and is not an RC.
- v2 source resolves the public page behind the full-page Agent tab and binds current-page tasks to that document. Page capture, redaction, navigation invalidation, and results still require physical-device acceptance.
- v2 source places the process-wide remote-debugging latch in front of Android DevTools HTTP/socket startup, including deferred startup. Once an Incognito Profile trips the latch, pending and later starts are rejected for the rest of the process; physical-device validation remains open.

Android remains **No-Go** until a current-source build and device acceptance are complete.

## Protected coordination and private build prerequisites

Deployment of these prerequisites belongs to the packaging window. `quinn` remains a trusted administrator. No runner account, site, signing route or service is provisioned by this code change. FORMAL private builds fail before copying, allocating a number or creating a signing spool unless protected split-account coordination and provider admission are available.

The protected site root and its ancestry must be owned by administrator UID 0, distinct from the sync UID. This explicit trust anchor does not infer administrator status from source ownership; quinn retains administrator access and performs provisioning in the packaging window. Use an administrator-owned root without group/other write, or an administrator-owned sticky shared root whose sticky semantics protect administrator/builder-owned entries. Keep `.aegis-cipd.lock` administrator- or builder-owned with its original inode; grant sync the access needed for the existing flock. On a non-sticky `0755` administrator-owned site root, also pre-create a single-link `0644` `.aegis-android-sync-architecture` file owned by `syncUid` alongside `.gclient` so sync and checkout rotation can update the sync receipt in place. Create exactly one `.aegis-producer-site-<32 lowercase hex siteId>` directory owned by the unprivileged builder, with sync granted read/traverse only, for example `0755` or `2750` with a shared read group. Group/other write on coordination is rejected. GTest and every candidate use its shared `.aegis-ci-lock`; Android also retains the existing site flock.

The administrator must protect `.aegis-android-site.json` against sync modification or replacement: administrator ownership, one regular-file link, no group/other write. Its schema is `schemaVersion: 1`, `siteId`, `syncUid`, `buildUid`, `coordinationInode`, `lockInode`. Record the existing coordination/lock inodes under the exclusive site lease; build UID is nonzero and differs from sync UID. Device numbers are deliberately not pinned, so remounting the original filesystem remains possible. A registered site's missing/replaced registration, coordination or lock fails closed, including through a bind alias. Source metadata cannot register a site or authorize a replacement.

Before admitting the first upgraded candidate, the administrator must confirm the greatest number already allocated or consumed across both checkouts, retained private jobs and delivery records. Under the same exclusive lease, initialize builder-owned `android-build-counter.json` in coordination to at least that confirmed monotonic floor (`{"schemaVersion":1,"number":<confirmed maximum>}`), without group/other write. Never initialize it from an empty new private output or lower it during migration/retry. Existing reservations retain their names and volume bindings. If the builder cannot remove a legacy root reservation, including under sticky-directory rules, retirement refuses before deleting output or spool; the administrator must migrate that marker under the lease, then retry. Single-account legacy jobs may drain without a private root; stop admitting old-format jobs before migration.

Fork PR #444 switches the APK, candidate and AAB production paths together with the formal provider. Remove the transitional single-account admission in `android_build_uses_private_inputs` as part of that change. Provision an existing mode-`0700` `AEGIS_ANDROID_PRIVATE_BUILD_ROOT` owned by the unprivileged builder, outside the registered site. The provider must expose the integer `ANDROID_PRIVATE_INPUTS_API = 2` and callable `git`, `admit_android_sync`, `verify_android_private_deps` and `verify_android_private_gcs`. Keep product drivers, depot_tools and the provisioned `CUSTOM_CIPD_CLIENT` in protected builder/administrator storage, including when using offline archives. Provider or sync admission failure stops production before copying, consuming a number or creating a spool. Independent CIPD verification can issue a `tool-inventory` receipt. Formal builds require a sealed `build-inputs` receipt.

Admission binds the reviewed product commit, protected site ID, registered donor Chromium/V8 HEADs, source device/inode, committed Chromium base, x64 sync host and configuration/receipt digests. The `gitDependencies` map gives each selected recursive Git dependency as a path under `src/` and its full 40-character commit ID. V8 is admitted separately through `donorV8Head`. The snapshot copies only tracked entries from the admitted Chromium, V8 and dependency revisions, checking file bytes and symlink targets against Git blobs and regular-file executable bits against Git modes. Gitlinks alone do not admit nested repositories. `gitDependenciesSha256` must match the digest of the admitted map. The patched private Chromium HEAD/tree and V8 tree retain their own identities, and dependency and tool verification uses the admitted donor identities.

The provider's `generatedFiles` manifest must contain exactly these hook outputs with their expected SHA-256 digests. The `gclient_args.gni` digest must also match `gclientArgsSha256`.

- `src/build/config/gclient_args.gni`
- `src/build/util/LASTCHANGE`
- `src/build/util/LASTCHANGE.committime`
- `src/build/util/MINIBRANCH`
- `src/gpu/config/gpu_lists_version.h`
- `src/skia/ext/skia_commit_hash.h`
- `src/gpu/webgpu/DAWN_VERSION`
- `src/gpu/webgpu/dawn_commit_hash.h`

The complete GCS archive set covers Clang, Clang runtime and Rust, plus Linux WebUI Node (`node-linux` at `src/third_party/node/linux`) and `node_modules` (`node-modules` at `src/third_party/node/node_modules`), both from the `chromium-nodejs` bucket. Verify each archive's destination, bucket, object name, generation, size and SHA-256, and the private payload manifest and digests. Verify the selected CIPD package instances and payload bytes separately.

The formal `build-inputs` receipt binds the full admission through `syncAdmissionSha256`, along with the private source device/inode, product/source identities and build profile. Seal verified inputs in builder-owned `origin.json`. Source verification and GN use that sealed context. After compilation, revalidate source, Git dependencies, generated files, CIPD and GCS before recording or hashing the retained artifact. The retained handoff rechecks generated files and GCS payloads using the recorded admission and sealed GCS receipt. ARM64 with the pinned x64 tools through QEMU remains an allowed workaround.

Protected packaging resolves the build-owned registry and retained `android-build-*` job, and hashes/copies its private APK/AAB and symbols. Keep private source/output and builder-owned coordination provenance through package recording. Only a successfully recorded sealed package may retire producer artifacts. Missing `AEGIS_ANDROID_PRIVATE_BUILD_ROOT` for a private job refuses before public/spool cleanup or reservation release, including after interrupted private cleanup. Restore the original private root and mounts and retry. Durable cleanup proof survives until public output, spool and reservation have been retired successfully. A recorded same-runner receipt can be replayed from the original sealed artifact by checking the original jobs, certificate, source and immutable record after retirement. Failed, cancelled or interrupted work retains evidence for reconciliation.

An APK output key with an existing private registry or provenance record cannot be rebuilt or replaced. Choose a fresh physical direct child of `src/out` and use the same `OUT_DIR` for build, package and status, for example `OUT_DIR="$CHROMIUM_ROOT/src/out/AegisAndroid-2" pnpm --filter @gcsa-aegis/browser build:android`, then run the following commands with `CHROMIUM_ROOT` and `AEGIS_ANDROID_PRIVATE_BUILD_ROOT` set to the same locations used for the build.

```bash
OUT_DIR="$CHROMIUM_ROOT/src/out/AegisAndroid-2" pnpm --filter @gcsa-aegis/browser package:android
OUT_DIR="$CHROMIUM_ROOT/src/out/AegisAndroid-2" pnpm --filter @gcsa-aegis/browser status --android
```

On a single-account site, APK build and package check the active checkout against the existing runner `AEGIS_CI_CONFIG` or, for a local checkout, `apps/browser/.chromium-root` when configured. The configured site can acquire its first shared package lock. New local builds write an APK build receipt, which packaging verifies whenever it exists. A historical local APK without a receipt can still be packaged. Its identity records `sourceArtifactBinding: false`, and packaging does not create a build receipt for it. `--legacy-unbound-apk` remains accepted for local callers.

Plain `status` selects desktop. `status --android` checks the selected APK and its Android source lineage. Protected outputs resolve through their retained build. `OUT_DIR` applies to the selected platform.
From a wrapper that already holds the site lease, call `bash apps/browser/scripts/status.sh --android` from the repository root and pass the open lease descriptor to Bash.

Safe APK names contain only letters, digits, dots, underscores and hyphens, start with a letter or digit, have at most 64 characters and contain no `..`. The `AegisAndroidDelivery-*` names are reserved for the admitted AAB route. Previous records, APKs and failed private jobs remain preserved; selecting a fresh output does not delete them. Private APK identity snapshots use the Android pin/version and sealed inputs; they remain diagnostic snapshots without compile, device or release attestation.

## Supported build environment

Chromium Android clients cannot be built directly on macOS or Windows. During S1 development, `aegis-android-linux-arm64` executes the pinned **Linux x86-64 toolchain** through QEMU to target Android `arm64-v8a`; a native x86-64 Linux host uses the same pins and checks ([runner migration](https://github.com/quinn521/aegis-browser/issues/383)). Before switching runners, verify installed Android tool packages against Chromium DEPS on both routes. This project requires a dedicated Linux checkout with:

- at least 200 GB of available disk space;
- enough memory for a Chromium build;
- the pinned Chromium base and exact patch inputs; and
- no reuse of the macOS checkout as an Android build tree.

## Build the S1 APKs

Set `CHROMIUM_ROOT` to the dedicated checkout containing `src/` and `.gclient`, enable Android in `.gclient`, and run the sync launcher from the native Linux shell. On an ARM64 runner, set `AEGIS_ANDROID_GCLIENT_RUNNER` to the absolute path of its executable x86-64 QEMU wrapper; native x86-64 Linux can run the commands directly. Use the [tool payload check](#verify-cipd-tool-payloads) to verify installed CIPD tools.

```bash
set -e
export CHROMIUM_ROOT="${CHROMIUM_ROOT:?Set the dedicated Android checkout path}"
bash apps/browser/scripts/enable-android-gclient.sh
bash apps/browser/scripts/fetch-chromium.sh
src="$CHROMIUM_ROOT/src"
"$src/third_party/android_toolchain/ndk/toolchains/llvm/prebuilt/linux-x86_64/bin/clang" --version
"$src/third_party/android_build_tools/aapt2/cipd/aapt2" version
"$src/third_party/jdk/current/bin/java" -version
```

A missing record, an architecture-only record such as `x64`, or a record from before checkout and dependency selection were bound together requires one new Android sync. Repeat the sync if the checkout, Chromium pin or dependency selection changes. After syncing, apply the pinned Android and V8 patch series. Run the build steps below in the runner's normal shell.

```bash
set -e
export CHROMIUM_ROOT="${CHROMIUM_ROOT:?Set the dedicated Android checkout path}"
bash apps/browser/scripts/apply-patches.sh --android
export AEGIS_ANDROID_ALLOW_ARM64_HOST=1
bash apps/browser/scripts/build-android.sh
bash apps/browser/scripts/build-android.sh --internal-access-options alpha
bash apps/browser/scripts/status.sh --android
OUT_DIR="$CHROMIUM_ROOT/src/out/AegisAndroidInternalAlpha" bash apps/browser/scripts/status.sh --android
```

`status --android` checks that each output directory matches the Android source lineage and prints the artifact digests.
For a renamed Linux bind mount, set `CHROMIUM_SRC` to the mount and `CHROMIUM_ROOT` to the producer’s shared gclient root. Sync records the checkout identity there and packaging uses its checkout lock.

Ordinary APK and App Bundle builds keep Access Options disabled. The internal Alpha profile builds its product APK, instrumentation APK and embedded-server support APK. For internal DEV use `bash apps/browser/scripts/build-android.sh --internal-access-options debug`.

For sideloading the default product, `pnpm --filter @gcsa-aegis/browser package:android` writes `apps/browser/dist/GCSA-aegis.apk` (launcher `GCSA-aegis`). The internal profiles use `out/AegisAndroidInternalAlpha` or `out/AegisAndroidInternalDebug`.
The package step checks the local successful-build manifest and APK digest. Run the default build again if that manifest is missing.

Run the generated Chromium launcher on a dedicated device. It installs `AegisAccessOptionsTest.apk` and `ChromiumNetTestSupport.apk` and stages the test data. The test APK replaces the installed `com.gcsa.aegis` package.

```bash
"$CHROMIUM_ROOT/src/out/AegisAndroidInternalAlpha/bin/run_aegis_access_options_test_apk" \
  --device "$ANDROID_SERIAL"
```

Verify A210-01/02 on physical arm64 hardware using the corresponding product APK and record the device, OS and artifact digest with each result.

For the `android-access-options-admission` receipt, install the exact default APK on an isolated device and open an ordinary HTTP(S) tab. Open the browser menu and confirm standard items such as New tab are visible. Check that the Access Options row and dialog are absent, then retain the menu capture and device log with the APK digest. Record the internal Alpha or DEV instrumentation results separately.

## Acceptance criteria

1. In a clean Linux checkout using x64 tools, replay the Chromium and V8 series from the independent Android pin, then verify the complete source tree and product version.
2. Build successfully and record the repository commit, Android pin, patch-series identities, runner architecture, toolchain versions, GN profile, package ID, version, ABI, and SHA-256 for each APK/AAB.
3. Verify final package ID, version, launcher name, icons, permissions, native libraries, and signing structure.
4. 在专用实机保留旧版资料，以原包名和签名安装升级包，核对资料兼容、正常网页、`chrome://aegis`与核心保护。首次安装另用隔离设备验证，不通过卸载旧版规避升级兼容问题。
5. Verify page capture, document binding, redaction, confirmation, navigation invalidation, and result handling on device.
6. Run startup, background/foreground, crash, storage, update, and network acceptance without residual processes or unexplained outbound traffic, and verify that delayed DevTools startup cannot bypass the Incognito process latch.
7. Treat a passing internal candidate as separate from Play publication readiness.

## Play Store boundary

Play delivery uses its own AAB workflow ([Android CD tracking](https://github.com/gcsagroup/aegis-browser/issues/276) · [Play Store readiness](./play-store.md)). Validate `0.8.0` on `internal` when CD resumes, and release `1.0.0` on `production` after development; signing, upload, and installation each need their own receipt. After an older producer finishes and its package is recorded, set `AEGIS_ANDROID_RETIRE_SOURCE` to a clean checkout of its original commit when running `retire-producer-output` with the upgraded tool; the run ID, source commit, and tree must match the sealed package record.

The project currently has no production upload key, Play Console application, uploaded artifact, or approved Data Safety declaration.

## Deliberately out of scope

- iOS or a WebView shell
- CDP as an Android product feature
- a local model sidecar as an Android promise
- building Android in the existing macOS checkout

Related public documents: [Browser README](../README.md) and [fork architecture](./fork-architecture.md).

### Verify CIPD tool payloads

Use an already synchronized Android site and the corresponding product checkout. The site
uses Linux x64 depot_tools, either on Linux x64 or through QEMU on the ARM64 runner.
The build preparation in fork PR #444 handles site migration, Chromium and V8 replay,
and the Git dependencies. An independent inventory job checks the CIPD registrations
and installed tool bytes and publishes a `tool-inventory` receipt.

Set `CHROMIUM_ROOT` to the gclient site and `ANDROID_SOURCE_HEAD` to the expected
Chromium commit of that checkout. Run from the root of the reviewed product checkout.
Set `DEPOT_TOOLS_DIR` to the selected depot_tools installation on Linux. Use the
provisioned Linux x64 CIPD binary from that installation. On an ARM64 runner,
set `CUSTOM_CIPD_CLIENT` to the absolute path of its provisioned x64 binary.

```bash
set -euo pipefail
export DEPOT_TOOLS_UPDATE=0 PYTHONDONTWRITEBYTECODE=1
: "${CHROMIUM_ROOT:?Set the dedicated Android gclient site}"
: "${ANDROID_SOURCE_HEAD:?Set the verified Chromium HEAD}"
DEPOT_TOOLS_DIR=$(cd -- "${DEPOT_TOOLS_DIR:?Set the selected depot_tools directory}" && pwd -P)
export CUSTOM_CIPD_CLIENT="${CUSTOM_CIPD_CLIENT:-$DEPOT_TOOLS_DIR/.cipd_client}"
[[ "$CUSTOM_CIPD_CLIENT" = /* && -f "$CUSTOM_CIPD_CLIENT" && -x "$CUSTOM_CIPD_CLIENT" ]]
expected=$(awk '$1 == "linux-amd64" && $2 == "sha256" {print $3}' "$DEPOT_TOOLS_DIR/cipd_client_version.digests")
[[ "$expected" =~ ^[0-9a-f]{64}$ ]]
actual=$(sha256sum < "$CUSTOM_CIPD_CLIENT")
[[ "${actual%% *}" = "$expected" ]]
job=$(python3 -ISB -c 'from pathlib import Path
from runpy import run_path
import sys, tempfile
trusted = run_path("apps/browser/scripts/ci/android_cipd.py")["trusted_build_directory"]
parent = trusted(Path(sys.argv[1]))
print(tempfile.mkdtemp(prefix="aegis-android-tools.", dir=parent))' "${ANDROID_JOB_TMPDIR:-${TMPDIR:-/tmp}}")
android_pin=$(python3 -ISB -c 'import json; print(json.load(open("apps/browser/ci-pins/android.json"))["commit"])')
python3 -ISB apps/browser/scripts/ci/android_cipd.py --source "$CHROMIUM_ROOT/src" \
  --chromium-commit "$android_pin" --source-head "$ANDROID_SOURCE_HEAD" \
  --snapshot-parent "$job" --profile apk >"$job/receipt.json"
```

Choose `apk`, `internal` (including instrumentation) or `aab` (including bundletool).
The receipt records the authenticated packages and the SHA-256 of their inventory.
Keep its private `toolRoot` directory through inspection. The following initialization is for legacy single-account inventory only. For FORMAL split-account builds, the administrator must protect and register the existing lock as described above. Before first inventory use on a legacy
site, have the sync account initialize the persistent `.aegis-cipd.lock` using the same
checkout lock as the sync script. From the reviewed product checkout, run this as the
sync account with `CHROMIUM_ROOT` exported. The example grants read access to the
lock's existing group, which should include the verification account when it differs
from the sync account.

```bash
(
  umask 027
  source apps/browser/scripts/common.sh
  lock_chromium_cipd_site
  chmod g+r -- "$CHROMIUM_ROOT/.aegis-cipd.lock"
)
```

Keep the lock inode in place between runs. The sync account needs write access to the
lock and the verifier needs read access. For separate accounts, also authorize the exact
Chromium and V8 checkout paths (`$CHROMIUM_ROOT/src` and `$CHROMIUM_ROOT/src/v8`) with Git's protected `safe.directory` configuration. For a bind-mounted
solution, pass its mount as `--source` and the original installation root as `--site-root`.
The verifier checks that the mount and that site's `src` resolve to the same filesystem
directory and expose the same package trees while it holds the site's lock.

**Rotate the shared runner checkout.** Keep the registered site directory and its
lock inode in place. Prepare the replacement standalone Git checkout at
`$CHROMIUM_ROOT/src.next`. Both runner maintenance and packaging use
`bash apps/browser/scripts/rotate-android-checkout.sh` with `CHROMIUM_ROOT`
exported. The command takes the same exclusive lock as sync and packaging and
atomically exchanges `src` and `src.next`. The previous checkout remains at
`src.next`. A busy lock or a filesystem without Linux atomic exchange support
leaves both checkouts in place. All operators that replace the shared checkout
must use this entry point.

Copying an existing APK to a distribution directory uses a shared lock on the registered site. The packaging account needs read access to the provisioned lock. When a build passes its exclusive lease to packaging, the lease remains exclusive. Sync, compilation and checkout rotation continue to require exclusive access.

During sync, Aegis checks the destinations from each incoming DEPS revision before depot_tools prepares its Git, CIPD or GCS outputs. The host probe, configuration probe and sync use gclient from the same complete depot_tools installation on PATH. Linux uses matching CIPD and vpython3 launchers. Wheel preparation uses the selected QEMU runner unless `AEGIS_VPYTHON_WHEEL_RUNNER` specifies another interpreter launcher. An ARM64 runner can supply all three through the same x64 QEMU command wrapper with `AEGIS_ANDROID_GCLIENT_RUNNER`.

Before exchanging the directories, rotation verifies each prepared Git index and tracked file against the registered revision and compares the installed package contents. Keep shared Git object caches outside both checkouts. Rotation preserves both names when either checkout still has registered linked worktrees. Rotation checks registrations under both names and requires portable Git worktree paths. Preserve package owners, groups, mode bits and Linux POSIX ACLs, including directory traversal permissions. Linux desktop builds and native Access tests hold the same site lock through compilation. Use the locked sync to change dependency versions. A bind-mounted output or V8 subtree must expose its original parent in the runner's mount namespace. A dedicated volume can be mounted at its filesystem root.

For a producer that predates both site receipts and reservations, the first cleanup checks the original compile and package jobs against the recorded package. A separate signer also requires its owned slot on the original handoff share. Keep both volumes available until cleanup finishes.

For an Android candidate whose source directory is bind-mounted, set `CHROMIUM_ROOT` to the registered site containing `.gclient`. The candidate locks that site and checks both the Chromium and V8 indexes before applying patches. After the package is recorded, cleanup waits up to five minutes for a concurrent tool inventory to release its lock.

As the last step before Actions can admit signing, the producer reserves the active checkout for its run ID under the site lock. Rotation, sync and patch application wait until the signed package is recorded and its producer output is retired. A cancelled signing job retains the checkout for operator reconciliation. The diagnostic identifies its run. For an upgrade, stop admitting old-format jobs and let active builds, signing and package registration finish. From the original producer mount, take the exclusive site lock and reconcile legacy output and spool markers with the run and package records. Preserve the evidence for failed runs. Enable the new site-level reservations after reconciliation. The operator-VM route reads its separate spool and uses its existing handoff lifecycle.

If a compile stops after this reservation is published, restore the producer’s original mount configuration and set `GITHUB_RUN_ID` to the failed run. The output and handoff volumes retain per-run markers across runner reboots and remounts. Run `python3 scripts/release/android-delivery.py recover-failed-compile` with read access to Actions. It checks the original workflow and first-attempt jobs, releases only the matching reservation, and keeps the build output and spool for inspection. A failed signing job continues to require package reconciliation.

On Linux, sync checks the selected CIPD client and asks the same gclient launcher
to evaluate its Chromium DEPS `host_cpu` before changing the checkout. A configuration
that selects Android uses the committed `apps/browser/ci-pins/android.json` revision
and requires Linux x64 gclient and CIPD. Desktop sync honors the selected
`GCLIENT_FILE` in the checkout root. Put the QEMU
launchers on `PATH` ahead of the `DEPOT_TOOLS_DIR` fallback. Only 64-bit x64 and ARM64
Linux hosts are supported. Each checkout and architecture uses a separate wheel
cache by default. Its loopback proxy asks the OS for a free port, then publishes
the endpoint for reuse by that cache. For x64 sync, set
`AEGIS_ANDROID_X64_WHEELHOUSE` to select a cache or
`AEGIS_ANDROID_X64_PYPI_PROXY_PORT` to select an explicit port.

For offline verification, pass `--archives DIR` with the reference archives named
`<instance-id>.cipd` and the original `resolved-versions.txt` produced by CIPD.
The verifier checks the resolution file and reads installed registrations with the
provisioned client directly. Online verification fetches each package by its DEPS selector. If needed, put `CIPD_CACHE_DIR` on a volume with space for the packages.

Fork PR #444 owns formal verification for the APK, candidate and AAB producers, including
binding the Chromium and V8 trees and pinned Git dependencies to the verified CIPD
inventory and mounting those private tools read-only during compilation.

When bumping Chromium, read the Linux x64 package names and versions from that commit's DEPS.
For Dawn, verify the Chromium gitlink and recursive DEPS declaration, then read the Linux amd64 and arm64
Go selectors from that Dawn revision's DEPS. Record the Dawn revision and DEPS blob under `dawn` in the
CIPD pins. Formal sync admission must include that revision at `src/third_party/dawn` in `gitDependencies`.
Every Android build profile verifies and stages both Go packages because Tint selects a host tool at runtime.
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
