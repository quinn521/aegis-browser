> **2026-11-24 · 安全更新源码候选**　桌面 `158.0.8127.89`、Android `158.0.8127.92`。包含官方 Variations 输入校验修复 CVE-2026-134401；未标注已被利用。原 Ver 7.5 (344) 产物仍对应旧内核及原构建提交，不作为本候选验收。新版本编译、三平台签名和实机升级验收尚未完成；下次真实编译前递增产品构建号。

[English](./android.md) | [**简体中文**](./android.zh-CN.md) | [繁體中文](./android.zh-TW.md)

# Android 状态：No-Go

本文只覆盖 Android 浏览器目标。iOS 和 WebView 壳不在当前产品范围内。

## 当前证据边界

Android 构建需要独立的非特权构建账号，并设置 `AEGIS_ANDROID_PRIVATE_BUILD_ROOT`，指向注册 Chromium 站点之外、构建账号所有且权限为 `0700` 的既存目录。产品脚本、depot_tools 和 CIPD 核验程序应位于构建账号或受信管理员保护的目录。复制与核验期间持有站点锁，编译和产物摘要使用保留的私有源码及输出，打包通过构建账号保存的记录定位产物。产品构建需与 #444 的递归依赖核验器一起启用，工具盘点可独立运行。旧 runner 启用产品构建前需要完成账号隔离。

- Android 使用正式 Stable `155.0.8059.39`，桌面使用 `155.0.8059.40`。Android 保留独立的 `ci-pins/android.json` 与 `patches-android/` 输入。
- 预留 application ID 为 `com.gcsa.aegis`；预留不证明已经形成有效包或 Play 身份。
- 2026-10-09 源码候选为 Ver 2.2 (144)，versionCode `2002000144`，含276个Chromium补丁与3个V8补丁。完整Chromium重放通过，与已验证桌面源码仅有官方 `chrome/VERSION` 差异；共享Agent修复和桌面手势的平台限制均保留，不会在Android开启桌面手势。APK构建、签名、包身份及真机验收仍待完成。
- 当前没有绑定身份的 APK 或 AAB。即使存在 `$HOME/Desktop/GCSA-aegis.apk` 之类的历史文件，也不能映射到当前源码，更不是 RC。
- v2 源码会解析全页 Agent 标签背后的公开网页，并把当前页面任务绑定到该文档。页面采集、脱敏、导航失效和结果仍需真机验收。
- v2 源码将进程级远程调试 latch 置于 Android DevTools HTTP/socket 启动之前，并覆盖延迟启动。无痕 Profile 一旦触发 latch，本进程内待处理和后续启动都会被拒绝；真机验证仍未完成。

在完成当前源码构建和真机验收前，Android 维持 **No-Go**。

## 受支持的构建环境

Chromium Android client 不能直接在 macOS 或 Windows 上构建。本项目需要独立的 Linux checkout 和固定版本的 **x86-64 工具链**，并满足：

- 至少 200 GB 可用磁盘空间；
- 足够完成 Chromium 构建的内存；
- 精确固定的 Chromium 基线与补丁输入；以及
- 不把现有 macOS checkout 复用为 Android 构建树。

开发期间，`aegis-android-linux-arm64` runner 通过 QEMU 执行 Linux x64 工具。后续切换到原生 x64 主机时沿用相同的版本和校验。

## 未来构建入口

在已经同步的 Android Linux 工作区，按[独立工具校验步骤](./android.md#verify-cipd-tool-payloads)核对固定的 CIPD 工具。fork PR #444 负责旧 runner 的同步升级、Chromium 与 V8 补丁重放、Git 依赖验证和产品构建回执。

共享 runner 轮换源码时，站点维护和打包都使用同一个入口。导出 `CHROMIUM_ROOT`，在站点内准备独立 Git 检出 `src.next`，再运行 `bash apps/browser/scripts/rotate-android-checkout.sh`。它与同步任务共用 `.aegis-cipd.lock` 独占锁。同步期间轮换会被拒绝。成功后两个目录原子交换，旧检出保存在 `src.next`。站点目录和锁文件应一直保留。

复制现有 APK 到分发目录时，打包账号只需能读取登记站点的锁文件，可与工具盘点同时运行。从构建继承的独占锁保持独占。同步、编译和轮换检出仍须独占访问。

候选源码通过绑定挂载访问时，将 `CHROMIUM_ROOT` 指向包含 `.gclient` 的登记站点。候选构建在该站点持锁，检查 Chromium 和 V8 的 Git 索引后才应用补丁。签名包登记后，若工具核验仍持有读锁，清理作业最多等待五分钟。

Actions 放行签名前的最后一步，编译作业在持锁期间按运行编号保留当前检出。签名包登记并清理该次编译输出后，才放行轮换、同步和补丁应用。若签名取消，保留检出，并在报错中显示运行编号供维护者核对。升级时先停止接入旧格式的新作业，等在途编译、签名和包登记自然结束。维护者从原始打包挂载点取得站点独占锁，按运行编号核对旧输出、签名交接目录和包登记记录，保留失败作业的证据。核对完成后启用站点级预留。操作员虚拟机签名继续使用独立暂存区和原有交接流程。

同步时，Aegis 在 depot_tools 写入 Git、CIPD 或 GCS 目录前，逐级核对新检出的 DEPS 声明的目标。宿主探测、配置探测和同步统一使用 PATH 上同一套完整的 depot_tools。Linux 的 CIPD 和 vpython3 使用相同架构。准备 wheel 时默认使用所选 QEMU 启动器，可通过 `AEGIS_VPYTHON_WHEEL_RUNNER` 单独指定。ARM64 runner 可用 `AEGIS_ANDROID_GCLIENT_RUNNER` 指定同一个 x64 QEMU 启动器。

轮换前，逐个对照登记的 Git 修订核验候选检出的暂存区和已跟踪文件，并核对已安装的包内容。共享 Git 对象缓存应放在两个检出目录之外。任一检出仍登记了关联工作树时，轮换会保留原目录。轮换会核对两个目录名下的登记，并检查 Git 工作树路径能否随检出移动。保留包及其上级目录的属主、属组、权限位和 Linux POSIX ACL。Linux 桌面构建和原生 Access 测试在编译期间持有同一把站点锁。变更依赖版本请使用持有独占锁的同步入口。绑定挂载输出目录或 V8 子树时，runner 的挂载命名空间须能看到其原始父目录。独立卷可挂载在文件系统根。

旧作业同时缺少站点回执和预留记录时，首次清理会按包记录核对原编译和打包作业。使用独立签名机的作业还须核对原交接卷上属于本次运行的目录。请保持两个卷可用，直至清理完成。

输出卷和签名交接卷各自保存本次运行的标记，runner 重启或重新挂载后仍可核对。如果编译在预留发布后中断，恢复原打包挂载配置，将 `GITHUB_RUN_ID` 设为失败的运行编号，用可读取 Actions 的账号执行 `python3 scripts/release/android-delivery.py recover-failed-compile`。命令核对首次运行及其作业，确认编译失败且签名未开始后释放对应预留，保留构建输出和交接目录。签名阶段失败仍按包记录对账。

预期候选路径如下，但它们**当前不是已验收输出**：

- `$CHROMIUM_ROOT/src/out/AegisAndroid/apks/ChromePublic.apk`
- `apps/browser/dist/GCSA-aegis.apk`
- application ID：`com.gcsa.aegis`
- 启动器名称：`GCSA-aegis`

开展商店工作前，还必须定义并验证 AAB 路径和 Play 签名身份。

## 验收条件

1. 在使用 x64 工具链的干净 Linux 源码目录，从固定基线精确重放 Chromium 与 V8 补丁序列。
2. 构建成功，并由清单绑定根仓库 commit、Chromium commit、两套补丁序列身份、GN 参数和 APK/AAB SHA-256。
3. 验证最终包名、版本、启动器名称、图标、权限、原生库和签名结构。
4. 在专用实机保留旧版资料，以原包名和签名安装升级包，核对资料兼容、正常网页、`chrome://aegis`与核心保护。首次安装另用隔离设备验证，不通过卸载旧版规避升级兼容问题。
5. 在真机验证页面采集、文档绑定、脱敏、确认、导航失效和结果处理。
6. 完成启动、前后台、崩溃、存储、升级和网络验收，不能留下残留进程或无法解释的出站，并验证延迟 DevTools 启动不能绕过无痕进程 latch。
7. 内部候选通过与 Play 可发布仍是两道独立门禁。

## Play Store 边界

旧打包作业完成且包已登记后，用新版工具执行 `retire-producer-output` 时，可将 `AEGIS_ANDROID_RETIRE_SOURCE` 指向原提交的干净检出目录。作业编号、源码提交和树必须与封存记录一致。

参见 [Play Store 准备情况](./play-store.zh-CN.md)。项目当前没有生产 upload key、Play Console 应用、已上传产物或获批的 Data Safety 声明。

## 刻意不做

- iOS 或 WebView 壳
- 把 CDP 作为 Android 产品功能
- 把本地模型 sidecar 写成 Android 承诺
- 在现有 macOS checkout 中构建 Android

相关公开文档：[Browser README](../README.zh-CN.md) 和 [fork 架构](./fork-architecture.zh-CN.md)。
