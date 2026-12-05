> **2026-11-24 · 安全更新源码候选**　桌面 `158.0.8127.89`、Android `158.0.8127.92`。包含官方 Variations 输入校验修复 CVE-2026-134401；未标注已被利用。原 Ver 7.5 (344) 产物仍对应旧内核及原构建提交，不作为本候选验收。新版本编译、三平台签名和实机升级验收尚未完成；下次真实编译前递增产品构建号。

[English](./android.md) | [**简体中文**](./android.zh-CN.md) | [繁體中文](./android.zh-TW.md)

# Android 状态：No-Go

本文只覆盖 Android 浏览器目标。iOS 和 WebView 壳不在当前产品范围内。

## 当前证据边界

Android 受保护站点构建需要独立的非特权构建账号，并设置 `AEGIS_ANDROID_PRIVATE_BUILD_ROOT`，指向注册 Chromium 站点之外、构建账号所有且权限为 `0700` 的既存目录。产品脚本、depot_tools 和 CIPD 核验程序应位于构建账号或受信管理员保护的目录。复制与核验期间持有站点锁，编译和产物摘要使用保留的私有源码及输出，打包通过构建账号保存的记录定位产物。旧 runner 启用受保护产品构建前需要完成账号隔离。

- Android 的当前内核版本和提交见 `ci-pins/android.json`，补丁输入见 `patches-android/`。
- 预留 application ID 为 `com.gcsa.aegis`；预留不证明已经形成有效包或 Play 身份。
- 2026-10-09 源码候选为 Ver 2.2 (144)，versionCode `2002000144`，含276个Chromium补丁与3个V8补丁。完整Chromium重放通过，与已验证桌面源码仅有官方 `chrome/VERSION` 差异；共享Agent修复和桌面手势的平台限制均保留，不会在Android开启桌面手势。APK构建、签名、包身份及真机验收仍待完成。
- 当前没有绑定身份的 APK 或 AAB。即使存在 `$HOME/Desktop/GCSA-aegis.apk` 之类的历史文件，也不能映射到当前源码，更不是 RC。
- v2 源码会解析全页 Agent 标签背后的公开网页，并把当前页面任务绑定到该文档。页面采集、脱敏、导航失效和结果仍需真机验收。
- v2 源码将进程级远程调试 latch 置于 Android DevTools HTTP/socket 启动之前，并覆盖延迟启动。无痕 Profile 一旦触发 latch，本进程内待处理和后续启动都会被拒绝；真机验证仍未完成。

在完成当前源码构建和真机验收前，Android 维持 **No-Go**。

## 受保护协调目录与私有构建前提

这些前提由打包窗口部署，`quinn` 仍是受信管理员。本次代码修改不配置 runner 账号、站点、签名路由或服务。FORMAL 私有构建必须先通过受保护的分账号协调与 provider 准入，才允许复制、分配构建号或创建签名 spool。

受保护站点根目录及其祖先须归管理员 UID 0 所有，并与同步 UID 不同。这是明确的信任锚，不根据源码所有者推定管理员身份；quinn 保留管理员权限，在打包窗口配置这些前提。可用管理员所有且 group/other 不可写的根目录，或管理员所有的 sticky 共享根目录，以 sticky 语义保护管理员及 builder 所有的持久条目。`.aegis-cipd.lock` 须归管理员或 builder 所有，保留原 inode，并授予 sync 使用现有 flock 所需的访问；若站点根目录为管理员所有且非 sticky 的 `0755`，须在 `.gclient` 旁预先创建归 `syncUid` 所有的单链接 `0644` `.aegis-android-sync-architecture`，供同步与检出轮转原位更新回执；分账号场景还须在受保护的 Git 配置中将精确的 `$CHROMIUM_ROOT/src` 与 `$CHROMIUM_ROOT/src/v8` 路径加入 `safe.directory`。只建立一个 `.aegis-producer-site-<32位小写十六进制 siteId>`，归非特权 builder 所有；sync 仅有读取与遍历权限，例如 `0755` 或配共享只读组的 `2750`。协调目录的 group/other 写权限会被拒绝。GTest 与各平台 candidate 共用其中的 `.aegis-ci-lock`，Android 另保留原有站点 flock。

管理员保护 `.aegis-android-site.json`，防止 sync 修改或替换：管理员所有、单链接普通文件、group/other 不可写。字段为 `schemaVersion: 1`、`siteId`、`syncUid`、`buildUid`、`coordinationInode`、`lockInode`。持独占站点锁登记现有协调目录及锁 inode；builder UID 非零且不同于 sync。设备号不固化，以允许原文件系统重新挂载。已注册站点缺失或替换注册文件、协调目录或锁时必须拒绝，绑定挂载别名同样适用，不得退回 legacy。源码提供的元数据不能注册站点或授权替换。

首次接纳新版 candidate 前，管理员须核对两个 checkout、保留的私有 job 与交付记录中所有已分配或消耗的最大构建号。持同一独占锁，把协调目录内 builder 所有、group/other 不可写的 `android-build-counter.json` 初始化为不低于这个已确认的单调下限（`{"schemaVersion":1,"number":<已确认最大值>}`）。不能用空的私有输出作为零起点，也不能在迁移或重试时降低计数。旧 reservation 保留原名和卷绑定。如果 builder 无权移除根目录内的旧 reservation，包括 sticky 语义的限制，退役在删除 output/spool 前拒绝；由管理员持锁迁移该标记后重试。真正的旧单账号作业可继续排空，无需私有根目录；迁移前先停止接收旧格式的新作业。

Fork PR #444 负责正式 provider 及其与 APK 和 AAB 产出流程的集成。provider 须提供整数 `ANDROID_PRIVATE_INPUTS_API = 2` 及可调用的 `git`、`admit_android_sync`、`verify_android_private_deps` 和 `verify_android_private_gcs`。产品脚本及预配置的 `CUSTOM_CIPD_CLIENT` 须位于 builder 或管理员保护的存储中，使用离线归档时也适用。如果 provider 缺失或不兼容、client 缺失，或准入缺失或无效，正式流程必须在创建 spool 前停止。独立 CIPD 校验仍可签发 `tool-inventory` 回执。正式构建必须使用封存的 `build-inputs` 回执。

准入绑定已审阅的产品提交、受保护的 site ID、已注册 donor 的 Chromium/V8 HEAD、源码设备号与 inode、固定 Chromium 基线、x64 同步架构和配置及回执摘要。`gitDependencies` 将每个选定的递归 Git 依赖表示为 `src/` 下的路径及其完整的 40 字符提交 ID。V8 通过 `donorV8Head` 单独准入。快照仅复制已准入的 Chromium、V8 和依赖修订中的已跟踪条目，对照 Git blob 校验文件内容和符号链接目标，并对照 Git 模式校验普通文件的可执行位。仅有 gitlink 不足以准入嵌套仓库。`gitDependenciesSha256` 必须与准入映射的摘要一致。打补丁后的私有 Chromium HEAD/tree 与 V8 tree 保留各自身份，依赖和工具校验使用已准入的 donor 身份。

provider 的 `generatedFiles` 清单必须恰好包含以下 hook 输出及其预期 SHA-256 摘要。`gclient_args.gni` 的摘要还必须与 `gclientArgsSha256` 一致。

- `src/build/config/gclient_args.gni`
- `src/build/util/LASTCHANGE`
- `src/build/util/LASTCHANGE.committime`
- `src/build/util/MINIBRANCH`
- `src/gpu/config/gpu_lists_version.h`
- `src/skia/ext/skia_commit_hash.h`
- `src/gpu/webgpu/DAWN_VERSION`
- `src/gpu/webgpu/dawn_commit_hash.h`

Dawn 的 Linux amd64 和 arm64 Go 工具使用其固定版本的递归 DEPS 声明。校验 CIPD 内容时同时核对 Chromium 的 Dawn gitlink、Dawn 提交和 DEPS blob。

完整的 GCS 归档集合涵盖 Clang、Clang runtime 和 Rust，以及 `chromium-nodejs` bucket 中的 Linux WebUI Node（`node-linux`，目的地为 `src/third_party/node/linux`）和 `node_modules`（`node-modules`，目的地为 `src/third_party/node/node_modules`）。校验每个归档的目的地、bucket、对象名、generation、大小和 SHA-256，以及私有 payload 清单和摘要。单独校验选定的 CIPD 包实例及其内容。

正式 `build-inputs` 回执通过 `syncAdmissionSha256` 绑定完整准入记录，同时绑定私有源码设备号与 inode、产品和源码身份及构建 profile。在 builder 所有的 `origin.json` 中封存已校验的输入。源码校验与 GN 使用封存的上下文。编译结束后，记录或计算保留产物摘要前，重新校验源码、Git 依赖、生成文件、CIPD 和 GCS。交接保留产物时，使用已记录的准入信息和封存的 GCS 回执重新校验生成文件和 GCS payload。ARM64 仍可通过 QEMU 使用固定的 x64 工具。

打包通过 builder 所有的 registry 定位保留的 `android-build-*` job，读取私有 APK/AAB 与符号并计算摘要；注册站点的 `src/out` 用于生命周期管理。保留私有源码、输出及 builder 所有的协调 provenance，直到包已登记。只有封存包成功登记后才可退役产物。私有作业缺少 `AEGIS_ANDROID_PRIVATE_BUILD_ROOT` 时，必须在公共输出/spool 清理或释放 reservation 前拒绝，私有清理中断后也一样。恢复原私有根目录与挂载后重试；持久清理证明保留到公共输出、spool 和 reservation 全部清理成功。失败、取消或中断的作业继续保留证据供核对。

若某个 APK 输出键已有私有 registry 或 provenance 记录，就不能在该键下重新构建或替换产物，也不能覆盖保留的 registry 或 provenance。请选择一个符合安全命名规则、且为 `src/out` 的全新物理直接子目录，并在构建、打包和状态查询中使用同一个 `OUT_DIR`，例如先执行 `OUT_DIR="$CHROMIUM_ROOT/src/out/AegisAndroid-2" pnpm --filter @gcsa-aegis/browser build:android`，然后将 `CHROMIUM_ROOT` 和 `AEGIS_ANDROID_PRIVATE_BUILD_ROOT` 保持为构建时的路径，运行以下命令。

```bash
OUT_DIR="$CHROMIUM_ROOT/src/out/AegisAndroid-2" pnpm --filter @gcsa-aegis/browser package:android
OUT_DIR="$CHROMIUM_ROOT/src/out/AegisAndroid-2" pnpm --filter @gcsa-aegis/browser status --android
```

默认的 `status` 检查桌面端。`status --android` 检查保留的私有 APK 及其 Android 源码谱系。`OUT_DIR` 仅用于所选平台。
若外层脚本已持有站点租约，请在仓库根目录直接执行 `bash apps/browser/scripts/status.sh --android`，并将打开的租约描述符传给 Bash。

安全的 APK 名称只能包含英文字母、数字、点、下划线和连字符，必须以英文字母或数字开头，最多 64 个字符，且不能包含 `..`。`AegisAndroidDelivery-*` 名称保留给已获准入的 AAB 路由。既有记录、APK 和失败的私有作业均须保留；选择新输出不会删除它们。私有 APK 身份快照使用 Android 固定基线（pin）/版本与已封存输入；这些快照仅供诊断，不构成编译、设备或发行验收证明。

## 受支持的构建环境

Chromium Android client 不能直接在 macOS 或 Windows 上构建。S1 开发前期，`aegis-android-linux-arm64` runner 通过 QEMU 执行固定的 **Linux x86-64 工具链**（目标 ABI 为 `arm64-v8a`），后续切换到原生 x86-64 Linux 主机时沿用相同的版本和校验（[runner 迁移](https://github.com/quinn521/aegis-browser/issues/383)）。切换前，两种 runner 都须按 Chromium DEPS 核对已安装的 Android 工具包。本项目需要独立的 Linux checkout，并满足：

- 至少 200 GB 可用磁盘空间；
- 足够完成 Chromium 构建的内存；
- 精确固定的 Chromium 基线与补丁输入；以及
- 不把现有 macOS checkout 复用为 Android 构建树。

## 站点维护、轮换与 S1 APK 构建

在已经同步的 Android Linux 工作区，按[独立工具校验步骤](./android.md#verify-cipd-tool-payloads)核对固定的 CIPD 工具。

共享 runner 轮换源码时，站点维护和打包都使用同一个入口。导出 `CHROMIUM_ROOT`，在站点内准备独立 Git 检出 `src.next`，再运行 `bash apps/browser/scripts/rotate-android-checkout.sh`。它与同步任务共用 `.aegis-cipd.lock` 独占锁。同步期间轮换会被拒绝。成功后两个目录原子交换，旧检出保存在 `src.next`。站点目录和锁文件应一直保留。

复制现有 APK 到分发目录时，打包账号只需能读取登记站点的锁文件，可与工具盘点同时运行。从构建继承的独占锁保持独占。同步、编译和轮换检出仍须独占访问。

候选源码通过绑定挂载访问时，将 `CHROMIUM_ROOT` 指向包含 `.gclient` 的登记站点。候选构建在该站点持锁，检查 Chromium 和 V8 的 Git 索引后才应用补丁。签名包登记后，若工具核验仍持有读锁，清理作业最多等待五分钟。

Actions 放行签名前的最后一步，编译作业在持锁期间按运行编号保留当前检出。签名包登记并清理该次编译输出后，才放行轮换、同步和补丁应用。若签名取消，保留检出，并在报错中显示运行编号供维护者核对。升级时先停止接入旧格式的新作业，等在途编译、签名和包登记自然结束。维护者从原始打包挂载点取得站点独占锁，按运行编号核对旧输出、签名交接目录和包登记记录，保留失败作业的证据。核对完成后启用站点级预留。操作员虚拟机签名继续使用独立暂存区和原有交接流程。

同步时，Aegis 在 depot_tools 写入 Git、CIPD 或 GCS 目录前，逐级核对新检出的 DEPS 声明的目标。宿主探测、配置探测和同步统一使用 PATH 上同一套完整的 depot_tools。Linux 的 CIPD 和 vpython3 使用相同架构。准备 wheel 时默认使用所选 QEMU 启动器，可通过 `AEGIS_VPYTHON_WHEEL_RUNNER` 单独指定。ARM64 runner 可用 `AEGIS_ANDROID_GCLIENT_RUNNER` 指定同一个 x64 QEMU 启动器。

轮换前，逐个对照登记的 Git 修订核验候选检出的暂存区和已跟踪文件，并核对已安装的包内容。共享 Git 对象缓存应放在两个检出目录之外。任一检出仍登记了关联工作树时，轮换会保留原目录。轮换会核对两个目录名下的登记，并检查 Git 工作树路径能否随检出移动。保留包及其上级目录的属主、属组、权限位和 Linux POSIX ACL。Linux 桌面构建和原生 Access 测试在编译期间持有同一把站点锁。变更依赖版本请使用持有独占锁的同步入口。绑定挂载输出目录或 V8 子树时，runner 的挂载命名空间须能看到其原始父目录。独立卷可挂载在文件系统根。

旧作业同时缺少站点回执和预留记录时，首次清理会按包记录核对原编译和打包作业。使用独立签名机的作业还须核对原交接卷上属于本次运行的目录。请保持两个卷可用，直至清理完成。

输出卷和签名交接卷各自保存本次运行的标记，runner 重启或重新挂载后仍可核对。如果编译在预留发布后中断，恢复原打包挂载配置，将 `GITHUB_RUN_ID` 设为失败的运行编号，用可读取 Actions 的账号执行 `python3 scripts/release/android-delivery.py recover-failed-compile`。命令核对首次运行及其作业，确认编译失败且签名未开始后释放对应预留，保留构建输出和交接目录。签名阶段失败仍按包记录对账。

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

旧 runner 只有 `x64` 记录、缺少记录或记录未同时绑定检出目录与依赖选择时，升级后重新同步一次。替换检出目录、升级 Chromium pin 或更改依赖选择后也要重新同步。同步后应用固定的 Android 和 V8 补丁序列，再回到 runner 的常规 shell 执行下列构建命令。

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

`status --android` 校验各输出目录与 Android 源码谱系一致，并核对对应 APK 产物。
Linux 容器的绑定挂载改名时，将 `CHROMIUM_SRC` 指向挂载目录，`CHROMIUM_ROOT` 指向与构建进程共享的 gclient 根目录。同步会在该根目录记录检出身份，打包时使用同一把锁。

普通 APK 和 App Bundle 关闭 Access Options。内部 Alpha 配置构建产品 APK、专用测试 APK 和测试服务器支持 APK。内部 DEV 使用 `bash apps/browser/scripts/build-android.sh --internal-access-options debug`。

默认产品用 `pnpm --filter @gcsa-aegis/browser package:android` 生成侧载包 `apps/browser/dist/GCSA-aegis.apk`，启动器名称为 `GCSA-aegis`。内部配置使用 `out/AegisAndroidInternalAlpha` 或 `out/AegisAndroidInternalDebug`。
打包会核对本地成功构建清单和 APK 摘要。清单缺失时，重新运行默认构建。

在专用设备上运行生成的 Chromium launcher。它会安装 `AegisAccessOptionsTest.apk` 和 `ChromiumNetTestSupport.apk`，并推送测试数据。专用测试 APK 会替换已安装的 `com.gcsa.aegis`。

```bash
"$CHROMIUM_ROOT/src/out/AegisAndroidInternalAlpha/bin/run_aegis_access_options_test_apk" \
  --device "$ANDROID_SERIAL"
```

随后用对应产品 APK 在 arm64 真机验证 A210-01/02，每份结果记录设备、系统与 APK 摘要。

`android-access-options-admission` 的回执使用本次普通 APK。在隔离设备安装后打开普通 HTTP(S) 标签，打开浏览器菜单并确认「新标签页」等标准菜单项已显示。核对 Access Options 一行及对话框均未显示，保留菜单快照、设备日志与 APK 摘要。内部 Alpha 或 DEV 的专用测试结果单独记录。

## 验收条件

1. 在使用 x64 工具链的干净 Linux 源码目录，从 Android 独立固定基线精确重放 Chromium 与 V8 补丁序列，核对完整源码树及产品版本。
2. 构建成功，并逐包记录根仓库 commit、Android pin、两套补丁序列身份、runner 架构、工具链版本、GN profile、应用 ID、版本、ABI 和 APK/AAB SHA-256。
3. 验证最终包名、版本、启动器名称、图标、权限、原生库和签名结构。
4. 在专用实机保留旧版资料，以原包名和签名安装升级包，核对资料兼容、正常网页、`chrome://aegis`与核心保护。首次安装另用隔离设备验证，不通过卸载旧版规避升级兼容问题。
5. 在真机验证页面采集、文档绑定、脱敏、确认、导航失效和结果处理。
6. 完成启动、前后台、崩溃、存储、升级和网络验收，不能留下残留进程或无法解释的出站，并验证延迟 DevTools 启动不能绕过无痕进程 latch。
7. 内部候选通过与 Play 可发布仍是两道独立门禁。

## Play Store 边界

Play 交付使用独立的 AAB 工作流（[Android CD 工单](https://github.com/gcsagroup/aegis-browser/issues/276) · [Play Store 准备情况](./play-store.zh-CN.md)）。恢复 CD 后用 `0.8.0` 验证 `internal`，开发结束后用 `1.0.0` 发布到 `production`；签名、上传和安装各自记录实际回执。旧打包作业完成且包已登记后，用新版工具执行 `retire-producer-output` 时，可将 `AEGIS_ANDROID_RETIRE_SOURCE` 指向原提交的干净检出目录；作业编号、源码提交和树必须与封存记录一致。

项目当前没有生产 upload key、Play Console 应用、已上传产物或获批的 Data Safety 声明。

## 刻意不做

- iOS 或 WebView 壳
- 把 CDP 作为 Android 产品功能
- 把本地模型 sidecar 写成 Android 承诺
- 在现有 macOS checkout 中构建 Android

相关公开文档：[Browser README](../README.zh-CN.md) 和 [fork 架构](./fork-architecture.zh-CN.md)。
