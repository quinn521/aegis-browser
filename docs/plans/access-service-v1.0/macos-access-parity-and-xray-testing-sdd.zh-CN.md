# macOS Access 与 Xray 验收设计

2026-12-16 修订 · [quinn521/aegis-browser#506](https://github.com/quinn521/aegis-browser/pull/506) · [quinn521/aegis-browser 原稿 @ 19ee7d82](https://github.com/quinn521/aegis-browser/blob/19ee7d82746bc26ee78e11431eafb4fd2fd14274/docs/plans/access-service-v1.0/macos-access-parity-and-xray-testing-sdd.zh-CN.md)

**先用同一开发包证明浏览器请求经指定出口到达源站，再用最终公证包独立验证首次启动和真实访问。** 本文以 fork 的 macOS 为验收对象。“已有”指能在基线中定位实现。测试源码、历史结果和打包脚本均不能证明新候选通过。

## 1. 两条基线和复用范围

| 仓库与提交 | 对验收的影响 |
| --- | --- |
| [quinn521/aegis-browser · origin/develop @ 30d0ba7d5516515f7ac35746155cd9c13a9fdcad](https://github.com/quinn521/aegis-browser/commit/30d0ba7d5516515f7ac35746155cd9c13a9fdcad) | [quinn521/aegis-browser#538](https://github.com/quinn521/aegis-browser/pull/538) 除 Android 变更外，也修复了 macOS 门户未响应或不可达时无法在本地切回手动模式、会话失效后网站加速状态未刷新的问题，见 [原基线 0724 补丁](https://github.com/quinn521/aegis-browser/blob/30d0ba7d5516515f7ac35746155cd9c13a9fdcad/apps/browser/patches/0724-preserve-local-mode-recovery.patch)、[回流后的 0791 补丁](../../../apps/browser/patches/0791-preserve-local-mode-recovery.patch) 和 [account_proxy.js](../../../apps/browser/overlay/chrome/browser/resources/aegis/account_proxy.js)。[quinn521/aegis-browser#469](https://github.com/quinn521/aegis-browser/pull/469) 的合入提交 [quinn521/aegis-browser @ ea304d12](https://github.com/quinn521/aegis-browser/commit/ea304d121abdae1a33ccfa541d09349a8b49e262) 已在此基线。旧补丁冲突已解决，混合空白脱敏、网页 WebSocket 路由和开发启动开关只需回归。 |
| [gcsagroup/aegis-browser · upstream/main @ 1720631c466f318fbda1e4a3a657dab285d7e6f5](https://github.com/gcsagroup/aegis-browser/commit/1720631c466f318fbda1e4a3a657dab285d7e6f5) | [gcsagroup/aegis-browser#384](https://github.com/gcsagroup/aegis-browser/pull/384) 更新站点面板、iOS 标签及私密会话检查和 macOS 签名，并将部分站点控制扩展到 Windows。[gcsagroup/aegis-browser#385](https://github.com/gcsagroup/aegis-browser/pull/385) 修复 iOS 无签名归档等检查，保留 Chromium 升级候选补丁。两项均未回流，后者没有补齐 Mac 核心分发证据。 |

两边的 [macOS 与 iOS 对齐规格](macos-access-ios-parity-sdd.zh-CN.md) 与 [gcsagroup/aegis-browser 同版原文](https://github.com/gcsagroup/aegis-browser/blob/1720631c466f318fbda1e4a3a657dab285d7e6f5/docs/plans/access-service-v1.0/macos-access-ios-parity-sdd.zh-CN.md) 内容相同，继续沿用原标签重试、用量和百站标准。[三端运行时设计](ios-macos-android-access-runtime-sdd.zh-CN.md) 仅见于 fork，前半为提案，末尾 M-A1 至 M-A5、I-A1 至 I-A3 是历史回环、模拟器和归档记录。渠道和调度以当前代码为准。首轮只验 Xray，第二核心与跨站共享实例的快速切换另行评审。

### 已有能力和需要补的证据

| 范围 | 上游 gcsagroup/aegis-browser 已有 | fork quinn521/aegis-browser 的验收重点 |
| --- | --- | --- |
| iOS 参照 | [WebKit 站点与落地页绑定](https://github.com/gcsagroup/aegis-browser/blob/1720631c466f318fbda1e4a3a657dab285d7e6f5/apps/ios/AegisApp/AccessHostStoreCoordinator.swift)、[原连接地区检测](https://github.com/gcsagroup/aegis-browser/blob/1720631c466f318fbda1e4a3a657dab285d7e6f5/apps/ios/AegisApp/AccessNetworkRegion.swift)、[双向规则与扩围审阅](https://github.com/gcsagroup/aegis-browser/blob/1720631c466f318fbda1e4a3a657dab285d7e6f5/apps/ios/AegisApp/AccessGeoSiteCache.swift)、[断点续传](https://github.com/gcsagroup/aegis-browser/blob/1720631c466f318fbda1e4a3a657dab285d7e6f5/apps/ios/AegisApp/AccessGeoSiteUpdateTransport.swift) 和[账户刷新](https://github.com/gcsagroup/aegis-browser/blob/1720631c466f318fbda1e4a3a657dab285d7e6f5/apps/ios/AegisApp/AccessAccountUsageRefreshCoordinator.swift) 均有实现。 | iOS 使用进程内核心和 WebKit 数据存储。fork 另有 [Link 渠道与目录合同](../../../apps/ios/AccessKit/AccessLinkPortalContract.swift)、[分层调度](../../../apps/ios/AccessKit/AccessAccountNodeScheduler.swift) 和[持久存储](../../../apps/ios/AccessKit/AccessPersistentDomainStore.swift)。复用行为用例，Mac 另查 Chromium 请求、子进程和源站收件。 |
| 节点和协议 | iOS [生成器](https://github.com/gcsagroup/aegis-browser/blob/1720631c466f318fbda1e4a3a657dab285d7e6f5/apps/ios/AccessKit/AccessOutboundConfigRegistry.swift) 含四种 VLESS、两种 VMess、Trojan 和 Hysteria2。[目录](https://github.com/gcsagroup/aegis-browser/blob/1720631c466f318fbda1e4a3a657dab285d7e6f5/apps/ios/AegisApp/AccessThreeXUIWebEntry.swift) 区分随包可用的预设和[需设备授权的密封资源](https://github.com/gcsagroup/aegis-browser/blob/1720631c466f318fbda1e4a3a657dab285d7e6f5/apps/ios/AegisApp/AccessExternalBetaEnvelope.swift)。[导入及恢复预设](https://github.com/gcsagroup/aegis-browser/blob/1720631c466f318fbda1e4a3a657dab285d7e6f5/apps/ios/AegisApp/AccessTestNodeViews.swift)已有入口，不能据 Beta 标签推断逐设备授权或已计量。macOS 已有 [Options 导入](https://github.com/gcsagroup/aegis-browser/blob/1720631c466f318fbda1e4a3a657dab285d7e6f5/apps/browser/overlay/chrome/browser/aegis/access/access_options_service.cc)、二维码、钥匙串和[四种 VLESS 配置生成](https://github.com/gcsagroup/aegis-browser/blob/1720631c466f318fbda1e4a3a657dab285d7e6f5/apps/browser/overlay/chrome/browser/aegis/access/access_test_node_native_config.cc)。 | 分开核对内部单节点、开发文件和账户目录。平台能生成配置，不代表该渠道允许新导入、激活或计费。 |
| macOS 网站通路 | [工具栏与额度](https://github.com/gcsagroup/aegis-browser/blob/1720631c466f318fbda1e4a3a657dab285d7e6f5/apps/browser/overlay/chrome/browser/ui/views/toolbar/aegis_toolbar_button.cc)、[失败页与原标签重试](https://github.com/gcsagroup/aegis-browser/blob/1720631c466f318fbda1e4a3a657dab285d7e6f5/apps/browser/overlay/chrome/browser/aegis/access/access_navigation_retry_tab_helper.cc)、[严格站点绑定和恢复](https://github.com/gcsagroup/aegis-browser/blob/1720631c466f318fbda1e4a3a657dab285d7e6f5/apps/browser/overlay/chrome/browser/aegis/access/access_site_proxy_bubble_controller.cc)、账户租约及请求隔离已有代码。 | 验证冷启动首包、原标签单次重试、登录回跳、预连接和网页 WS/WSS。指定远端 HTTPS 代理不经过本地 Xray。[上游路由测试](https://github.com/gcsagroup/aegis-browser/blob/1720631c466f318fbda1e4a3a657dab285d7e6f5/apps/browser/overlay/chrome/browser/aegis/access/access_proxying_url_loader_factory_browsertest.cc)没有第 4 节的两个 WebSocket 专项套件。 |
| 账户与自动选路 | [共享调度器及规则组件](https://github.com/gcsagroup/aegis-browser/blob/1720631c466f318fbda1e4a3a657dab285d7e6f5/apps/browser/overlay/components/aegis_access/BUILD.gn)已存在，未见该基线的 Mac 浏览器接入 fork 的账户节点源和网站加速控制器。 | [账户节点源](../../../apps/browser/overlay/chrome/browser/aegis/access/access_account_node_source.cc) 和[网站加速控制器](../../../apps/browser/overlay/chrome/browser/aegis/access/access_website_acceleration_controller.cc) 已接入 Mac。验收重点是实际生效的渠道、故障换代、规则更新和计量。 |

## 2. 先选通路，再选候选

按[原生渠道判定](../../../apps/browser/overlay/components/aegis_access/access_options_capability.h)、[构建身份](../../../apps/browser/overlay/chrome/browser/aegis/access/access_build_channel.cc)和[核心输入解析](../../../apps/browser/overlay/chrome/browser/aegis/access/access_local_core_manager.cc)记录实际构建参数、解析出的渠道和窗口类型。`is_debug`、产品渠道、签名身份各自独立。

| 通路 | 输入与限制 | 就绪依据 |
| --- | --- | --- |
| 内部 Options | `chrome://aegis/access-options` 要求显式 `debug` 或 `alpha` 并启用内部选项。Debug 普通窗口新导入支持 VLESS TCP REALITY/Vision、gRPC REALITY、TCP TLS/Vision、WS/TLS。内部 Alpha 新导入限 TCP REALITY。旧版 WS 记录恢复另测。 | [内部核心](../../../apps/browser/overlay/chrome/browser/aegis/access/access_internal_test_core_mac.cc) 从钥匙串引用生成配置，经标准输入传递。核对无认证 HTTP 或 SOCKS5 独占监听、子进程归属、文件描述符租约、受控 HTTPS 回显和浏览器登记。 |
| 开发文件及旧私有测试包 | 开发文件使用外部清单和获准节点。旧私有 Alpha/Beta 构建优先读取 `AegisAlphaAccess` 下配套的第 1 版清单和节点文件，有独立渠道与摘要检查。 | 这条路径用带随机凭据的回环 HTTP 代理和 HTTPS 204 探测。它不能证明 Options 无认证入站或门户订阅可用。私有资源包不得用于分发。 |
| Link 账户 | 普通用户配置在 DEV、Alpha、Beta 可接入[门户会话和目录](../../../apps/browser/overlay/chrome/browser/ui/webui/aegis/link_account_core.cc)。使用没有私有节点、没有开发覆盖参数的包和独立用户目录。旧 [AegisAccessAccount.json 绑定](../../../apps/browser/overlay/chrome/browser/aegis/access/access_account_mac.mm)和[远端 HTTP CONNECT 租约](../../../apps/browser/overlay/chrome/browser/aegis/access/access_paid_site_mac.mm)单独验收。 | 核对实际包内核心、每会话 HTTP Basic 认证、HTTPS 204 与登记。无凭据应返回 407，错误凭据也须拒绝，源站零收件。临时目录权限为 `0700`，配置文件以 `0600` 创建，就绪前删除。 |

账户功能与内部 Options 分开判定。私密窗口独立手动，不借用普通账户。

- DEV 与 Alpha 可选手动、自动和全局，可按分类选择社区规则或导入本地规则。`fixed-https:` 仅允许非官方 DEV、Alpha。
- Beta 只验手动和自动。旧全局设置应回落到手动，忽略分类和本地导入。自动模式按开关使用全量社区规则和登录后可用的门户规则。
- Stable/Release、无效或冲突身份应拒绝 Link 加速。未声明产品渠道且无私有资源时，按 [Chromium 渠道映射](../../../apps/browser/overlay/components/aegis_access/browser_request_metadata_seed.cc)核对。浏览器 `unknown` 映射到 DEV，但不授予内部 Options 权限。该情况下官方构建没有开发文件权限，账户加速仍关闭。

**负例从原生入口复核。** 在 Beta 和正式分发候选中验证直接导航、页面消息、导入、恢复、登记及预连接均不能启用内部测试节点或 `fixed-https:`。遇到旧绑定应保留保护意图，未重新授权前保持阻断。非官方构建中，`ResolveAccessAccountCoreManifestMac` 在账户准入且允许开发文件时仍可读取外部清单。必须另验缺授权、私有资源残留及开发输入覆盖，不能从 Options 禁用推断所有入口已关闭。

## 3. 本地开发与核心来源

### 3.1 锁定输入与包内位置

fork 锁定 [Chromium 158.0.8127.108](../../../apps/browser/CHROMIUM_VERSION) 和 [Xray v26.11.9 @ 676eaf66](../../../apps/browser/access-owned-core/owned-core-lock.json)。下列命令从仓库根目录运行。`CORE_DIR` 是私有工作区中尚未创建的目录绝对路径，`OUT` 指向独立的 Mac arm64 测试输出。使用 Python 3.11 或更高版本、锁定的 Go 工具链和已获准的依赖来源。准备步骤会构建核心，可能访问源仓库和模块服务。

```sh
python3 apps/browser/access-owned-core/prepare.py "$CORE_DIR"
XRAY_BIN="$CORE_DIR/xray"
DEV_MANIFEST="$CORE_DIR/core-manifest.json"
python3 apps/browser/access-owned-core/test_startup.py "$XRAY_BIN"
```

1. [准备脚本](../../../apps/browser/access-owned-core/prepare.py) 校验源提交、树、补丁、依赖及原始产物大小和摘要。生成的第 2 版开发清单用绝对 `binaryPath`。此时 `sourceArtifactSha256` 与 `binarySha256` 均等于锁中的 `artifact.sha256`。[启动测试](../../../apps/browser/access-owned-core/test_startup.py) 的唯一位置参数是原始 Xray 可执行文件。它校验原始摘要、标准输入未关闭时的辅助拨号器行为和文件描述符 3 上的监听租约移交，不覆盖 CONNECT、204、并发隔离或网页。
2. 需要包内核心时，在受控构建的签名前暂存阶段使用 `python3 apps/browser/access-owned-core/prepare.py --stage-app "$APP" --binary "$XRAY_BIN"`。`APP` 是该次构建尚待签名的应用副本。核对实际加载的 `<产品名> Framework.framework/Versions/<version>` 目录下的 `Helpers/xray` 和 `Resources/AegisAccessCore/core-manifest.json`。包内第 2 版清单使用 `binaryRelativePath`。普通 [build.sh](../../../apps/browser/scripts/build.sh) 只构建 `chrome`，签名脚本也可在没有核心时完成。缺少包内核心或清单时停止该项验收。
3. [开发签名脚本](../../../apps/browser/scripts/sign-chromium-app.sh)与[打包脚本](../../../scripts/release/macos-dmg.py)中的 `run_sign_commands` 分别调用[来源校验与清单封存](../../../scripts/licenses/third_party_notices.py)。正式 `package` 路径要求锁定原件。允许已签输入的开发流程还要核验核心和外层 Framework 的签名来源。先签核心，保留原始 `sourceArtifactSha256`，按签后实际字节封存 `binarySha256`，再签 Framework 和外层 App。对最终包复核二者、签名归属及许可声明。不能拿签后摘要直接比原始锁。
4. 走包内相对路径时，fork 内部节点和账户通路校验位置、真实文件及运行摘要后原位启动。拒绝路径逃逸、符号链接、用 `Current` 冒充实际版本、缺件和摘要不符。用合成夹具验证拒绝时无子进程和登记。运行时核对的是实际字节和 `binarySha256`，不能据此推断已重新比对源码锁。正式包还要排除外部绝对路径。[监听归属](../../../apps/browser/overlay/chrome/browser/aegis/access/access_owned_listener_mac.cc)核对进程身份和独占套接字，也不能证明发行身份或公证。

### 3.2 正常启动和签名范围

标准组件开发包使用 [run.sh](../../../apps/browser/scripts/run.sh)。`DEV_OUT` 是匹配 [aegis.gn](../../../apps/browser/args/aegis.gn) 的开发输出，`PROFILE` 是未占用的独立测试用户目录。第一条只预检，会打印参数且在签名和启动前返回。第二条正常启动。只传非敏感选项。

```sh
OUT_DIR="$DEV_OUT" AEGIS_USER_DATA_DIR="$PROFILE" AEGIS_RUN_DRY_RUN=1 bash apps/browser/scripts/run.sh --
OUT_DIR="$DEV_OUT" AEGIS_USER_DATA_DIR="$PROFILE" bash apps/browser/scripts/run.sh --
```

- [公共检查](../../../apps/browser/scripts/common.sh) 要求规范化后的构建参数与模板一致，并检查组件模式、用户目录占用、主程序时间及是否存在更新的补丁或源码输入。对 Mac App，默认通过开发签名流程后用 `open -n` 启动。现有 `AEGIS_RUN_DIRECT_BINARY=1` 只改变启动方式，仍走相同预检和签名流程。直接启动和系统启动都不保证继承终端的隐私权限或得到系统放行。记录实际入口、系统拒绝阶段和脱敏错误。拒绝时停止该项。
- 默认要求固定的 GCSA 签名身份。`AEGIS_MACOS_LOCAL_ACCEPTANCE=1` 仅供明确非官方的本地验收构建使用，需匹配的本机开发证书指纹和团队标识，分别由 `AEGIS_MACOS_LOCAL_SIGNING_IDENTITY` 和 `AEGIS_MACOS_LOCAL_SIGNING_TEAM` 提供。缺少身份即停止，不会自动改用临时签名。标准模板没有打开内部 Options。单独配置的内部包使用其获准的构建与签名流程，经系统正常启动，不能把自定义参数的输出当作标准模板产物。
- [run-release.sh](../../../apps/browser/scripts/run-release.sh) 要求匹配 Release 模板的非组件产物及构建清单和配套摘要，通过 `open -n` 启动，不负责签名或公证。[本机媒体副本](../../../apps/browser/scripts/build-mac-local-media.sh) 的临时签名只供本机检查。[内测 DMG](../../../scripts/release/macos-dmg.py) 的临时签名或 Developer ID 签名都不含公证。[正式打包脚本](../../../scripts/release/macos-stable-package.py) 的 `package-ad-hoc` 直接执行签名计划，没有调用上述封存流程，必须单独检查核心与清单是否匹配。
- 默认开发签名流程可能清除扩展属性，只用于自建开发副本。下载验收保留系统隔离标记和默认安全设置，不改锁、清单、权限或签名，不向浏览器授予额外系统权限。

**回流前重新核对。** gcsagroup/aegis-browser 的[签名入口](https://github.com/gcsagroup/aegis-browser/blob/1720631c466f318fbda1e4a3a657dab285d7e6f5/apps/browser/scripts/sign-chromium-app.sh)转交 [Python 签名脚本](https://github.com/gcsagroup/aegis-browser/blob/1720631c466f318fbda1e4a3a657dab285d7e6f5/apps/browser/scripts/sign_chromium_app.py)，默认使用 Developer ID、强化运行时和安全时间戳，按进程角色核对权限，另有本地开发分支。[启动脚本](https://github.com/gcsagroup/aegis-browser/blob/1720631c466f318fbda1e4a3a657dab285d7e6f5/apps/browser/scripts/run.sh) 没有 fork 的直接启动开关。[内部测试核心](https://github.com/gcsagroup/aegis-browser/blob/1720631c466f318fbda1e4a3a657dab285d7e6f5/apps/browser/overlay/chrome/browser/aegis/access/access_internal_test_core_mac.cc) 仍校验绝对路径输入后写出临时可执行文件，[许可检测](https://github.com/gcsagroup/aegis-browser/blob/1720631c466f318fbda1e4a3a657dab285d7e6f5/scripts/licenses/third_party_notices.py) 识别旧资源目录，[打包脚本](https://github.com/gcsagroup/aegis-browser/blob/1720631c466f318fbda1e4a3a657dab285d7e6f5/scripts/release/macos-dmg.py) 缺少 fork 的 Framework 核心封存流程。合并时逐项复测来源、签名顺序、只读原位启动和渠道拒绝，不能只保留外层签名成功的结果。

## 4. MAC-1 自动化测试（原 T0-C）

### 4.1 同一个测试目标有两种输入

先按 [GN 开关](../../../apps/browser/overlay/chrome/browser/aegis/access/alpha_access.gni)和[测试目标](../../../apps/browser/overlay/chrome/browser/aegis/access/BUILD.gn)核对生成图与实际可执行文件。标准模板的 `root_extra_deps` 只列了部分目标。下列测试使用独立测试构建，`is_official_build=false` 使 `AEGIS_DEV_LOCAL_NODE_ALLOWED` 为真。关闭 `aegis_alpha_test_node_enabled` 和 `aegis_beta_test_node_enabled`，对应资源目录均为空。明确设置 `aegis_access_product_channel="debug"`，确认无渠道冲突且解析为 `kDev`。内部激活套件另需 `aegis_access_internal_options=true`。

**真实节点组** 使用第 3 节生成的开发清单和配套的授权节点配置。`NODE_CONFIG` 为获准的私有 `node.json` 绝对路径，首个出站须符合第 6 节的文件解析条件。不能用分享链接或核心文件替代。先确认允许访问测试节点和外部 HTTPS 204 探测端点。只给下列用例传入两个文件路径。

```sh
"$OUT/access_local_core_manager_unittests" \
  --aegis-access-dev-core-manifest="$DEV_MANIFEST" \
  --aegis-access-dev-node-config="$NODE_CONFIG" \
  --gtest_filter='AccessLocalCoreManagerTest.AuthorizedNodeHttpsRecheckAndStop:AccessLocalCoreManagerTest.SessionEndingStopsAllReadyCoresWithoutUiReplies:AccessLocalCoreManagerTest.AuthorizedCoreWritesRestoresAndClearsHistory'

"$OUT/access_service_coordinator_unittests" \
  --aegis-access-dev-core-manifest="$DEV_MANIFEST" \
  --aegis-access-dev-node-config="$NODE_CONFIG" \
  --gtest_filter='AccessSiteProxyProductTest.*:AccessRetryNavigationProductTest.*'
```

[管理器的三例](../../../apps/browser/overlay/chrome/browser/aegis/access/access_local_core_manager_unittest.cc)必须逐例通过，分别证明经认证的就绪复查和停止、两个独立端口在会话结束时回收、日志恢复与清除。缺任一路径或构建不准入时，`ResolveAccessLocalCoreInput()` 在此开发分支返回空，三例会 `GTEST_SKIP()`。路径非空但摘要或配置不合法应拒绝启动。第二条是[站点与重试组件测试](../../../apps/browser/overlay/chrome/browser/aegis/access/access_site_proxy_product_unittest.cc)，即使用了真实核心也未操作完整浏览器。

**独立核心组** 使用原始可执行文件和测试自行构造的绑定。另起进程，不传开发清单和节点配置。

```sh
"$OUT/access_internal_test_core_mac_unittests" \
  --aegis-owned-core-test-binary="$XRAY_BIN"

"$OUT/access_local_core_manager_unittests" \
  --aegis-owned-core-test-binary="$XRAY_BIN" \
  --gtest_filter='AccessInternalCoreManagerMacTest.*:AccessInternalCoreInputMacTest.*:AccessLocalCoreFaultTest.*:AccessCoreLogTest.*:AccessLocalCoreManagerTest.MissingBindingCannotBecomeReady:AccessLocalCoreManagerTest.IncorrectBinaryPinCannotLaunch'
```

[独立核心测试](../../../apps/browser/overlay/chrome/browser/aegis/access/access_internal_test_core_mac_unittest.cc) 核对 `PinnedCoreLoadsNativeKeychainConfigViaPipeAndOwnsDistinctPorts` 和 `BundledFrameworkHelperLaunchesInPlaceInAlphaWithoutTempCopy`。后者构造模拟包。管理器目标也编入了[内部核心套件](../../../apps/browser/overlay/chrome/browser/aegis/access/access_internal_core_manager_mac_unittest.cc)，其中 `AccessInternalCoreManagerMacTest` 读取同一二进制开关，部分用例模拟或省略探测。缺核心会跳过相应用例。`--aegis-owned-core-test-binary` 无法提供上一组所需的授权清单与节点绑定，详见 [quinn521/aegis-browser#506 评审](https://github.com/quinn521/aegis-browser/pull/506#discussion_r4820709334)。

### 4.2 其余目标和浏览器选择器

| GN 声明位置 | 应逐个核对的目标 | 覆盖范围 |
| --- | --- | --- |
| [浏览器 Access](../../../apps/browser/overlay/chrome/browser/aegis/access/BUILD.gn) | `access_test_node_native_config_unittests`、`access_owned_listener_mac_unittests`、`access_test_node_vault_mac_unittests`、`access_options_store_unittests`、`access_options_service_unittests` | 配置生成、监听归属、钥匙串、保存冲突、发布和撤销 |
| [共享组件](../../../apps/browser/overlay/components/aegis_access/BUILD.gn) | `aegis_access_unittests`、`access_route_pool_isolation_unittests` | 前者核对 `AccessSocks5InboundParserTest`、`AccessProxyRouteAdapterTest`、`AccessLocalProxyAcceptanceTest` 的解析、代理和故障阻断。后者含 `ManagedSocks5RequestUsesNoAuthAndSingleProxy` 和连接池隔离，使用模拟套接字。 |
| [账户节点](../../../apps/browser/overlay/chrome/browser/aegis/access/BUILD.gn)及[浏览器模块](../../../apps/browser/overlay/chrome/browser/aegis/BUILD.gn) | `access_account_node_source_unittests`、`access_service_coordinator_unittests`、`aegis_browser_unittests` | 分别核对 `AccessAccountNodeSourceTest`、`AccessWebsiteAccelerationControllerTest` 和 `AccessAccountRefreshTest`。运行控制器及已存配置夹具时不要附加开发节点文件。 |

[浏览器模块](../../../apps/browser/overlay/chrome/browser/aegis/BUILD.gn) 中的 `browser_tests` 是源码集合。使用最终的 `browser_tests` 程序，按[选项页](../../../apps/browser/overlay/chrome/browser/aegis/access/access_options_browsertest.cc)、[请求适配](../../../apps/browser/overlay/chrome/browser/aegis/access/access_browser_request_adapter_browsertest.cc)和[请求路由](../../../apps/browser/overlay/chrome/browser/aegis/access/access_proxying_url_loader_factory_browsertest.cc)中的实际套件先列举再运行。

```sh
FILTER='AccessOptionsBrowserTest.*:AccessBrowserRequestAdapterBrowserTest.*'
FILTER="${FILTER}:AccessProxyingURLLoaderFactoryBrowserTest.*:AccessProxyingURLLoaderFactorySameFrameBrowserTest.*"
FILTER="${FILTER}:AccessRestoredProxyRuleBrowserTest.*:AccessLoadingPredictorPrefetchBrowserTest.*"
FILTER="${FILTER}:AccessStrictSiteProxyBrowserTest.*:AccessSearchPreconnectBrowserTest.*"
FILTER="${FILTER}:AccessWebSocketConnectProxyBrowserTest.*:AccessWebSocketHstsBrowserTest.*"
"$OUT/browser_tests" --gtest_list_tests --gtest_filter="$FILTER"
"$OUT/browser_tests" --gtest_filter="$FILTER"
```

所有目标逐套件核对选中数、执行数、成功、失败和跳过，保留首次失败及重跑结果。十组均须非空，特别核对 `WssEchoUsesRegisteredConnectProxy` 和 `HstsUpgradeMatchesWssPolicy`。两例使用内置服务器，不能证明外部 WS/TLS 节点可用。未准入的构建会跳过部分 Options 用例，须分开记录内部功能和受限渠道的拒绝测试。未生成、未运行、零匹配、禁用、跳过均不计通过，退出码为零也须核对明细。

[发布检查](../../../scripts/release/macos-access-tests.sh)只覆盖部分合同和原生测试。[账户回环测试](../../../apps/browser/scripts/macos_account_node_loopback_test.py) 的真实核心分支需在 macOS 设置 `AEGIS_MACOS_ACCEPTANCE_XRAY="$XRAY_BIN"`，缺条件会跳过。脚本以模拟包、本机临时签名副本、模拟门户和两个 REALITY 回环节点验证开发流程，未启动真实 Chromium，也未覆盖三档协议切换或服务端结算。

## 5. MAC-2 同一开发候选的实机验收

### 5.1 从一条真实链路开始

在已准入的内部 Debug App 中使用隔离的普通用户配置。通过已签名内部包的正常启动入口传入 `--aegis-access-dev-canary-base-url="$CANARY"`。使用获准的受控 HTTPS 地址，不含用户信息、查询串或片段。浏览器追加一次性 `nonce`，要求响应为 200、正文不超过 8192 字节且含本次标记，监听仍归属本代核心。默认用包内清单。仅允许开发文件的 Debug 可另传 `--aegis-access-dev-core-manifest`，内部 Alpha 使用包内清单。这里的节点来自 Options，不能用 `--aegis-access-dev-node-config` 代替。

1. 先通过原连接访问带唯一标记的受控页面，确认源站能区分原连接与指定出口。再按 [macOS Options 规格](macos-access-options-sdd.zh-CN.md) 导入获准的 SG01，明确选择 WS/TLS 出站和固定 SOCKS5 入站 `10806`，保存并应用。核对界面、原生登记和真实监听端口一致。
2. 从工具栏开启本站保护。区分用户已选择、核心就绪、网络服务已确认本代登记和页面已加载。记录准备、登记、首包和落地时间。用新的请求标记关联脱敏的 Chromium 网络日志（NetLog）、节点和源站收件，确认完整 HTTPS 内容。端口可连、探测通过或网页返回 200 任一单项均不足。
3. 依[回环合同](app-inbound-contract.zh-CN.md)和[macOS 入站规格](macos-app-inbound-sdd.zh-CN.md)分别验 A78-HTTP、A78-SOCKS。仅数字回环、无本地凭据和认证提示。拒绝外部地址、未知和过期登记。SOCKS5 另拒绝仅密码认证、BIND 和 UDP ASSOCIATE。用两个用户配置并发验证随机端口互异，登记值非 `0`、`1080`。固定端口占用时保持阻断，切换先撤销、回收并释放旧端口，禁止抢占。

### 5.2 四组出入站与六类请求

按[冻结规范修订 6](spec.zh-CN.md)的 A89 逐格记录。首条成功只覆盖一个场景。节点名是授权部署别名，同一服务器的多个入口不能算作独立部署。

| 出站 | 无认证 HTTP 入站 | 无认证 SOCKS5 入站 |
| --- | --- | --- |
| TEST01 · VLESS TCP REALITY/Vision | 待验 | 待验 |
| SG01 · VLESS WS/TLS | 待验 | 待验 |

每格分别记录入站与代次、上游认证结果、实际出站、加密握手和以下六类流量。**网页 WebSocket 和节点 WS 传输分别取证。** 保持原连接对照可用，分别停止核心、撤销授权和断开节点。确认旧流终止，受保护请求没有新增原连接流量、旁路解析、预连接或未授权代理收件。

每轮使用唯一受控域名，核对 SOCKS5 CONNECT 传递原始域名（`ATYP=0x03`），并对照本机解析器、受控 DNS 和源站记录。节点自身的引导解析另记。无法观察加密 DNS 路径时标明缺证。

| 场景 | 必须观察到的结果 |
| --- | --- |
| HTTP 与 HTTPS 主文档 | 首标签冷启、已保存站点恢复及网络服务重启均在首包前完成校验。受保护状态恢复中或损坏时先阻断。 |
| 跨源资源 | 图片、接口和同一内容分发域名在两个路由组并发时不串连接。独立标签重新判定。 |
| 重定向 | 核对每跳的主机、最终地址和实际内容。POST、经 303 跳转的写入链及方法不明的请求不自动重发。 |
| 上传与下载 | 用合成数据核对方向、长度、内容摘要和中断后的实际收件。不自动重放写入。 |
| 网页 WS 与 WSS | 分别验证握手、双向收发、强制安全升级和撤销后旧连接关闭。核心停止后新握手不能直连。 |
| 跨源登录 | 参照 [gcsagroup/aegis-browser 的 WebKit 登录用例](https://github.com/gcsagroup/aegis-browser/blob/1720631c466f318fbda1e4a3a657dab285d7e6f5/apps/ios/Tests/AegisTests/AccessHostRecoveryWebKitTests.swift)，在同一标签核对受信登录往返、落地页和隔离键。另开身份域名、关标签、关闭保护或换账户后不得继承临时授权。该用例不保证任意登录站点。 |

在内部配置和真实账户入口分别跑[阶段一 B2 五步与 B4 证据要求](../access-product-phase1-acceptance.zh-CN.md)。依次开启、经指定出口加载、制造故障并确认阻断、恢复并重建策略、关闭后回到浏览器原有连接。保留同次操作编号、开关界面和路由结果。[现有阶段一状态](../../audit/evidence/macos-access-product-phase1/status.json)为 `NOT_RUN`，不能据此填写新候选结果。

失败页点「通过代理重试」和已加载页开启保护都应等到发布确认，仅在发起标签、主机和导航仍有效时执行一次新的安全 GET。切页、关闭、停止或新导航须取消迟到重载。若首标签在原连接失败后白屏，或顶部界面渲染进程崩溃，保留首轮失败和复现条件，修复后用新候选重验。

## 6. fork 仍需补证或补齐的能力

### 6.1 地区判定和规则更新

**已有。** Mac [内置社区快照](../../../apps/browser/overlay/components/aegis_access/access_automatic_geosite_bundled.cc) 为 `20261128011702`，[fork iOS](../../../apps/ios/AegisApp/GeoSite/geosite-release.json) 与 [gcsagroup/aegis-browser iOS](https://github.com/gcsagroup/aegis-browser/blob/1720631c466f318fbda1e4a3a657dab285d7e6f5/apps/ios/AegisApp/GeoSite/geosite-release.json) 的包内快照均为 `20261203192555`。Mac 已有双向选路、地区手选与自动检测、社区缓存及整包更新。核对本次真正启用的版本、来源、摘要和方向，不能根据 iOS 版本推断 Mac 版本。

- **选路待验。** 用[规则引擎](../../../apps/browser/overlay/components/aegis_access/access_automatic_rule_engine.cc)与真实请求交叉验证。先核对企业限制、阻断、本站原连接、强制直连例外及显式保护，再看模式。自动模式中自定义优先于社区和门户的基础规则，同层直连优先，未命中回原连接。已保护网站缺授权或核心不可用时仍应阻断。按[网络环境 A1–A12](ios-network-region-sdd.zh-CN.md)在获准渠道测两地区 × 手动、自动全量、自动按分类 × 豆瓣、美团、YouTube、Wikipedia 共 24 组。首跳正确与整页成功分开统计。
- **隐私和限流待验。** Mac 通过普通配置请求 `/api/ipasn?include_location=1` 检测原连接，省略凭据、禁用缓存、绕开代理并拒绝重定向。超时 6 秒、成功缓存 180 秒、普通失败冷却 30 秒，429 读取数字型 `Retry-After`。恢复自动社区规则可触发请求，强制刷新可越过冷却。分别统计冷启、只打开设置、私密、受保护页面和未授权状态下的请求，零探测和严格限流仍需验证。换网后旧响应不得覆盖新结果。按 iOS 判定表测归一化 `CN`、港澳台、仅有原始代码及冲突值。未知时不扩大授权。手选地区和自动换区分开验，已批准的方向变化只提示一次。区分原连接地区和代理出口国家，不在日志保存真实地址。
- **续传与扩围尚缺同等实现。** 现有下载校验递增版本、官方发布摘要、校验文件及实收字节，数据文件请求有 60 秒超时。参照[续传 DL-1 至 DL-3](ios-geosite-resume-sdd.zh-CN.md)、[进度与重试](ios-geosite-update-ui-sdd.zh-CN.md)和 [gcsagroup/aegis-browser 的签名策略](https://github.com/gcsagroup/aegis-browser/blob/1720631c466f318fbda1e4a3a657dab285d7e6f5/apps/ios/AegisApp/AccessGeoSiteRemotePolicy.swift)补测或补齐下列行为。
  1. 每个普通配置只保留一份不超过 16 MiB 的临时文件，每 256 KiB 保存检查点，最长保留 24 小时。下载到 40% 时中断，重启后重新校验元数据，以强 ETag、`Range` 和 `If-Range` 请求原始字节。仅精确匹配的单段 206 可追加，200 从头处理，416 重置。测试持续有进度的慢网和真正停滞。
  2. 两窗口合并任务，取消后旧回调无效，私密窗口不能接管。校验完整长度、摘要、Ed25519 策略签名和版本水位。损坏、回滚、未下载完或范围未经确认时不得生效。新增超过 32 项且无法安全审阅时阻断扩围，保留原授权。

### 6.2 账户调度与协议边界

**#538 回归。** 在允许未登录用户调整网站加速的配置下，分别模拟门户请求一直未返回和门户不可达，确认无需等待门户即可从自动切回手动。另在设置页打开期间使会话失效，确认核验后页面自动刷新网站加速状态，保留已写入的手动选择。

**已有。** [站点控制器](../../../apps/browser/overlay/chrome/browser/aegis/access/access_site_proxy_bubble_controller.cc) 在普通用户配置、无旧节点输入且账户可用时选择托管节点源。核对 `/api/v1/auth/session`、`/api/v1/me/browser-proxies` 和 `/api/v1/me/browser-rules` 的同账户归属。[目录合同](../../../apps/browser/overlay/components/aegis_access/access_link_portal_contract.cc)与[分层调度器](../../../apps/browser/overlay/components/aegis_access/access_account_node_scheduler.h)已有 REALITY/Vision 主路径、Hysteria2 加速尝试及 VLESS XHTTP/TLS 备用路径。开发文件解析器 `SelectedOutbound` 只检查首个出站，识别 `vless/tcp/reality`、`hysteria/hysteria/tls` 和 `vless/xhttp/tls`，不接收 SG01 的 WS/TLS。上游对应[文件解析器](https://github.com/gcsagroup/aegis-browser/blob/1720631c466f318fbda1e4a3a657dab285d7e6f5/apps/browser/overlay/chrome/browser/aegis/access/access_local_core_manager.cc)只识别首种。

**缺证。** 分别验证连续两次健康探测失败后切换、启动失败或进程异常退出后立即切换，覆盖慢速 UDP 回落、直连节点全部失效、换网恢复、撤权、退出、换号和旧代响应。核对实际握手、独立部署、计量和失败时首包阻断。按冻结规范第 7 节，托管组的 `allowedEgressProfiles` 缺省时仅允许 REALITY/Vision，显式空集不可用。Beta/Release 扩展需按批次完成 W5、A89、渠道审查和签名策略校验。Hysteria2 另验 UDP 与账户计量，XHTTP 独立比较，均不能代替 WS/TLS。调度代码不等于已获发布许可。

**内部导入尚未覆盖的协议。** [共享向量](../../../fixtures/access/share-links)现为四组 VLESS，[原生测试](../../../apps/browser/scripts/test-aegis-access-native.sh)与[二维码解析](../../../apps/browser/overlay/chrome/browser/aegis/access/access_test_node_qr_mac.mm)可复用。按[扩展方案](ios-egress-protocols-groups-sdd.zh-CN.md)补齐 VMess WS/TLS、VMess HTTPUpgrade/TLS、Trojan TCP/TLS、Hysteria2 的文本和二维码正反例。逐项比对 Swift 与 C++ 的解析结果和拒绝原因，验证原生配置能通过锁定核心的实际握手。扩展输入上限 8192 字节，保留受限模式的 4096 字节边界。拒绝明文、不安全证书选项、原样转发用户配置、多出站和额外路由。验证禁用渠道零解析、零激活。[日志回归](../../../apps/browser/overlay/chrome/browser/aegis/access/access_core_log_unittest.cc)覆盖混合编码空白、查询参数和凭据的多种编码，保护值超过 256 项时整行抑制。扩展协议须新增对应秘密字段用例。

**预设与后置项。** 单个测试配置已有[保存冲突和激活保护](../../../apps/browser/overlay/chrome/browser/aegis/access/access_options_service.cc)。装包预设的选择、删除和恢复默认，设备授权密封目录及多来源统一管理尚未与 iOS 对齐。补齐时验证按渠道隔离钥匙串。切换时先停旧配置，或等待新代持久化和登记确认。旧代撤销未确认时，新代不能派发业务请求。通用多出口策略组与开发模拟下发另排，不重复建设账户调度器。

### 6.3 用量与续额

| 现有入口 | 待验行为 |
| --- | --- |
| [原生工具栏与设置](../../../apps/browser/overlay/chrome/browser/aegis/aegis_service_access_account.cc)的[共享刷新策略](../../../apps/browser/overlay/chrome/browser/aegis/access/access_account_refresh.h) | 同一普通用户配置最多一个请求。可见时每 5 秒、前台每 30 秒，后台停止，回前台立即刷新。手动请求在 1 秒内合并，失败后间隔 15 秒、30 秒。核对多窗口、旧数据提示、换账户和迟到响应。 |
| [Link 配额卡](../../../apps/browser/overlay/chrome/browser/resources/aegis/account_proxy.js)与[订阅数据校验](../../../apps/browser/overlay/chrome/browser/ui/webui/aegis/link_account_core.cc) | 另走 `/api/v1/me/subscription` 查询，常规刷新 60 秒，部分失败分支 10 秒，另验页面隐藏。核对十进制字节串，区分显式总额、已用和剩余与按上行、下行推导的用量。`剩余 = max(0, 总额 − 已用)`，缺失或冲突显示「—」，不能显示为零。 |
| 真实账户与服务端 | 用同一账户、周期和测量时间对齐上行、下行、总额、剩余与到期状态。验证专属凭据、未确认预留、重复结算、传输中耗尽及到期截止、跨日重置、确认续额后保留站点选择并在原标签重试。私密窗口不得显示普通账户数据。仅凭客户端刷新无法判定服务端执行。 |

## 7. MAC-3 默认 Gatekeeper 与最终同包验收

1. **绑定正式候选。** 按[macOS 交付设计](../macos-cd/SDD.zh-CN.md)核对构建排他锁、工作流提交、实际产品提交与树、Chromium 补丁树、构建参数、系统版本和架构。记录最终 DMG 摘要及应用和核心的签名身份、团队和两种核心摘要。更换任何产物须另起记录。
2. **核验分发链。** 正式 `package` 路径使用 Developer ID Application、强化运行时和安全时间戳。分别核对 App 和 DMG 公证、附票与验证结果。比对公证日志里核心的代码目录摘要（`cdhash`）与实际成品，核对核心没有在外层签名后被替换。[成品检查](../../../scripts/release/macos-stable-acceptance.py)含签名、系统评估、票据和无界面启动检查，仍缺 Finder 首启和实际核心启动证据。
3. **独立 Mac 首启。** 选择未接触过该候选、无开发者工具例外且安全策略默认的干净 Mac。保留从正常下载取得的隔离属性，按用户流程安装，从 Finder 离线首次打开，观察系统评估及首次开启保护时核心的实际执行位置和身份。若离线缺少账户授权，记录阻断阶段。另用干净环境，仅连通必要的授权、就绪探测与受控测试服务，在不能在线查询公证票据时补测核心首启。随后实测监听、登记、指定出口和源站收件。
4. **按真实渠道判定。** 当前 Stable 禁用账户加速时只能验证拒绝。不得注入开发参数或私有节点。缺少可合法启用保护的同一签名候选时，核心首启、账户及浏览器正向验收保持未执行。渠道准入和交付条件均满足后，在同一最终包重复六类请求、五步故障恢复与用量对账。授权不包含的协议单列未覆盖，不用其他组合替代。另验菜单退出和 `SIGTERM`，核对子进程、临时配置、监听和旧登记均已清理。
5. **百站逐行留证。** 沿用 iOS 原始 100 个网址及次序，分五组各 20 站。仅当用户开启一次就看到真实完整内容，且能核对同次路由时，才算首点成功。记录最终落地主机和首次结果，二次开启、验证码、登录限制、失败、缺证和未执行各列，重试不得覆盖首轮。报告首点成功数、实际执行数和总数 100。

回执按候选、渠道、启动方式和场景分开，给出测试名、时间、非敏感关联号、预期、实际、失败阶段和证据索引。仅保留脱敏网络事件和裁剪后的界面证据。禁止附原始网络日志、节点文件、分享链接、凭据、账户标识、完整请求或本机路径。

## 8. 上游跟踪与原讨论

原稿参照 [gcsagroup/aegis-browser @ f9f1dc48](https://github.com/gcsagroup/aegis-browser/commit/f9f1dc481116226312e0bffe217a69997757c72c) 和 [gcsagroup/aegis-browser @ 1ce6a7f4](https://github.com/gcsagroup/aegis-browser/commit/1ce6a7f41f7189eba3e9864d48b0c9b6af72b478)。下表按本次离线工单快照分组，评论保留当时的计划和失败记录。

| 仍开放的主题 | gcsagroup/aegis-browser 工单或评论 |
| --- | --- |
| 配置生成、浏览器与入站 | [上游 #253](https://github.com/gcsagroup/aegis-browser/issues/253) [原评论 #253](https://github.com/gcsagroup/aegis-browser/issues/253#issuecomment-7454778129) · [上游 #209](https://github.com/gcsagroup/aegis-browser/issues/209) [原评论 #209](https://github.com/gcsagroup/aegis-browser/issues/209#issuecomment-7454781391) |
| 双向选路和自动模式 | [上游 #256](https://github.com/gcsagroup/aegis-browser/issues/256) [原评论 #256](https://github.com/gcsagroup/aegis-browser/issues/256#issuecomment-7454783145) · [上游 #212](https://github.com/gcsagroup/aegis-browser/issues/212) [原评论 #212](https://github.com/gcsagroup/aegis-browser/issues/212#issuecomment-7454784436) |
| 分享、扩展协议与渠道准入 | [上游 #252](https://github.com/gcsagroup/aegis-browser/issues/252) [原评论 #252](https://github.com/gcsagroup/aegis-browser/issues/252#issuecomment-7454785976) · [上游 #337](https://github.com/gcsagroup/aegis-browser/issues/337) · [上游 #244](https://github.com/gcsagroup/aegis-browser/issues/244) [原评论 #244](https://github.com/gcsagroup/aegis-browser/issues/244#issuecomment-7454791037) · [上游 #213](https://github.com/gcsagroup/aegis-browser/issues/213) |
| 计量来源和后置节点管理 | [上游 #254](https://github.com/gcsagroup/aegis-browser/issues/254) [原评论 #254](https://github.com/gcsagroup/aegis-browser/issues/254#issuecomment-7454792513) · [上游 #255](https://github.com/gcsagroup/aegis-browser/issues/255) [原评论 #255](https://github.com/gcsagroup/aegis-browser/issues/255#issuecomment-7454794325) · [上游 #257](https://github.com/gcsagroup/aegis-browser/issues/257) |
| 首标签、界面稳定性与重试 | [上游 #165](https://github.com/gcsagroup/aegis-browser/issues/165) · [上游 #179](https://github.com/gcsagroup/aegis-browser/issues/179) · [上游 #140](https://github.com/gcsagroup/aegis-browser/issues/140) [原评论 #140](https://github.com/gcsagroup/aegis-browser/issues/140#issuecomment-7454796127) |
| 额度、购买、账户凭据与结算 | [上游 #159](https://github.com/gcsagroup/aegis-browser/issues/159) [原评论 #159](https://github.com/gcsagroup/aegis-browser/issues/159#issuecomment-7454797720) · [上游 #154](https://github.com/gcsagroup/aegis-browser/issues/154) · [上游 #155](https://github.com/gcsagroup/aegis-browser/issues/155) · [上游 #157](https://github.com/gcsagroup/aegis-browser/issues/157) · [上游 #158](https://github.com/gcsagroup/aegis-browser/issues/158) · [上游 #194](https://github.com/gcsagroup/aegis-browser/issues/194) |
| 核心签名、整包公证与同包验收 | [上游 #277](https://github.com/gcsagroup/aegis-browser/issues/277) [原评论 #277](https://github.com/gcsagroup/aegis-browser/issues/277#issuecomment-7454780005) · [上游 #271](https://github.com/gcsagroup/aegis-browser/issues/271) · [上游 #141](https://github.com/gcsagroup/aegis-browser/issues/141) [原评论 #141](https://github.com/gcsagroup/aegis-browser/issues/141#issuecomment-7454799554) |

同一快照中，gcsagroup/aegis-browser 的 [上游 #234](https://github.com/gcsagroup/aegis-browser/issues/234) 类型化节点、[上游 #251](https://github.com/gcsagroup/aegis-browser/issues/251) 保存恢复、[上游 #153](https://github.com/gcsagroup/aegis-browser/issues/153) 套餐查询和 [上游 #156](https://github.com/gcsagroup/aegis-browser/issues/156) 节点双向字节计量已关闭。[上游 #235](https://github.com/gcsagroup/aegis-browser/issues/235)、[上游 #240](https://github.com/gcsagroup/aegis-browser/issues/240) 仍开放，iOS 已有对应协议实现。工单状态与 fork 的候选实测分别记录。
