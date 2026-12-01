> **2026-11-24 · 安全更新源码候选**　桌面 `158.0.8127.89`、Android `158.0.8127.92`。包含官方 Variations 输入校验修复 CVE-2026-134401；未标注已被利用。原 Ver 7.5 (344) 产物仍对应旧内核及原构建提交，不作为本候选验收。新版本编译、三平台签名和实机升级验收尚未完成；下次真实编译前递增产品构建号。

> **2026-11-21 · Chromium 158 原生回归候选**　准备 Ver 7.5 (344)，桌面 `158.0.8127.37`、Android `158.0.8127.42`。保留原补丁前缀，当前桌面542项、Android359项。修复预取工厂、Agent导航和原生测试前提，并保留升级前的Aegis菜单统计编号。补丁回放不代替原生验收，最终本地构建、回归、独立复查与CI仍须完成；Android本轮仅验证源码，Windows暂缓，未完成签名或发行。详见[验证记录](../../../docs/audit/upstream-158-2026-11-20.zh-CN.md)。

> **2026-11-14**：本轮Android源码为正式 Stable `157.0.8103.78`，桌面为 `157.0.8103.79`；使用独立335项补丁，含310产品版本准备。原主线新增账户、本地核心及诊断功能按既定Mac平台设计验证，不宣称Android已实现。APK、原签名及真机验收仍待完成。

[**English**](./android.md) | [简体中文](./android.zh-CN.md) | [繁體中文](./android.zh-TW.md)

# Android status: No-Go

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

During S1 development, build Android APKs on the upstream `aegis-android-linux-arm64` runner. QEMU executes the Linux x86-64 tools pinned for the candidate, which target Android `arm64-v8a`. This is the interim build path and its APKs qualify for device acceptance. Move the default to native x86-64 Linux after a native build of the same candidate passes the package and device checks. [Runner migration](https://github.com/quinn521/aegis-browser/issues/383)

Before switching runners, verify the installed Android tool packages against Chromium DEPS on both routes. The candidate report tracks this verification separately from the Git dependency digest and the device result.

Default and internal APK builds start with fresh intermediates. Each local profile retains one previous build tree in `.aegis/previous-build.*`. Candidate CI retains one in `.aegis-ci/previous-build-*`. After preserving the needed artifacts and logs, move the reported archived tree off the build volume before rebuilding with existing outputs.

Prepare a dedicated Linux checkout with the following resources.

- at least 200 GB of available disk space;
- enough memory for a Chromium build;
- the pinned Chromium base and exact patch inputs; and
- no reuse of the macOS checkout as an Android build tree.

## Build the S1 APKs

Set `CHROMIUM_ROOT` to the dedicated checkout containing `src/` and `.gclient`, and set `target_os = ['android']` in `.gclient`. Run the sync launcher from the native Linux shell. On an ARM64 runner, set `AEGIS_ANDROID_GCLIENT_RUNNER` to the absolute path of its executable QEMU wrapper. The wrapper runs `python3`, `vpython3` and `gclient` with their arguments and the same checkout path in the x86-64 Linux userspace. Keep both commands in the launcher's process tree so it can wait for their descendants before releasing the checkout lock. Native x86-64 Linux can run the commands directly. Chromium's DEPS uses the x86-64 userspace to select the NDK, AAPT2 and JDK. Share the vpython cache and checkout paths with the native shell. The x64 wheel proxy uses port 4174, configurable with `AEGIS_ANDROID_X64_PYPI_PROXY_PORT`. If the launcher exits first, its remaining workers have six hours to finish. Set `AEGIS_WORKER_COMPLETION_TIMEOUT_SECONDS` to a positive number of seconds to change this deadline.

```bash
set -e
export CHROMIUM_ROOT="${CHROMIUM_ROOT:?Set the dedicated Android checkout path}"
bash apps/browser/scripts/fetch-chromium.sh --android-sync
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

node apps/browser/scripts/write-build-identity.mjs --verify-android-set alpha
```

The verifier checks that both manifests describe the same source and prints the product commit and SHA-256 of each product, instrumentation and test-support APK.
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

1. Verify the complete source trees against the Android pin and both series listed in its patch directory, then check the product version.
2. Record the repository commit, Android pin, patch trees, runner architecture, QEMU and compiler versions, GN profile, package ID, version, ABI and SHA-256 for each product, instrumentation and test-support APK.
3. Verify final package ID, version, launcher name, icons, permissions, native libraries, and signing structure.
4. 在专用实机保留旧版资料，以原包名和签名安装升级包，核对资料兼容、正常网页、`chrome://aegis`与核心保护。首次安装另用隔离设备验证，不通过卸载旧版规避升级兼容问题。
5. Verify page capture, document binding, redaction, confirmation, navigation invalidation, and result handling on device.
6. Run startup, background/foreground, crash, storage, update, and network acceptance without residual processes or unexplained outbound traffic, and verify that delayed DevTools startup cannot bypass the Incognito process latch.
7. Treat a passing internal candidate as separate from Play publication readiness.

## Play Store boundary

Play delivery uses its own AAB workflow. Validate `0.8.0` on `internal` when CD resumes. After development, release `1.0.0` on `production`. Signing, upload and installation each need their own receipt. [Android CD tracking](https://github.com/gcsagroup/aegis-browser/issues/276) · [Play Store readiness](./play-store.md)

## Deliberately out of scope

- iOS or a WebView shell
- CDP as an Android product feature
- a local model sidecar as an Android promise
- building Android in the existing macOS checkout

Related public documents: [Browser README](../README.md) and [fork architecture](./fork-architecture.md).
