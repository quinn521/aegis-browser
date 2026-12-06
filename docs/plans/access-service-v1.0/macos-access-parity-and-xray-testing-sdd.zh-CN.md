# macOS Access 与 iOS 主线对齐及无 DMG 签名 Xray 测试 SDD 计划

- **文档日期**：2026-12-06
- **设计基线**：
  - iOS Access `1.1.0-beta` 对齐参照：上游主线 `gcsagroup/aegis-browser` `main` @ [`f9f1dc481`](https://github.com/gcsagroup/aegis-browser/commit/f9f1dc481116226312e0bffe217a69997757c72c)（含 iOS `1.1.0-beta` 晋升 `#335`、规则刷新与 Beta 地区检测 `#503`、跨源登录选路保持 `#502`、Alpha 装包即用节点管理 `#333`、共享测试预设 `#331`、运行时许可声明 `#328`、GeoSite `20261203192555` `#327`）；当前 `upstream/main` HEAD [`1ce6a7f4`](https://github.com/gcsagroup/aegis-browser/commit/1ce6a7f41f7189eba3e9864d48b0c9b6af72b478) 在其上叠加 `#336` macOS 网站内容语言，不改变 iOS Access 参照基线
  - 开发分支基线：`quinn521/aegis-browser` `develop` @ [`32e9ef1a`](https://github.com/quinn521/aegis-browser/commit/32e9ef1abe7e51cc8a39dee60dd35b0b78bfa3e9)（在 [`4889c42c`](https://github.com/quinn521/aegis-browser/commit/4889c42c79ccaf4de738b9fdacc0d07529434634) 之上经 `#507` 回流 `#336` macOS 网站内容语言 `0613` 与 `#339`/`#505` 慢网活跃 GeoSite 下载修复）
  - 评审候选参照：[fork PR #469](https://github.com/quinn521/aegis-browser/pull/469)（原审 `f13137f3`；Slice S0 收口至 `develop@32e9ef1a`，桌面补丁顺延为 `0614`–`0640`、Android 补丁顺延为 `0367`，含 `access_core_log.cc` 混合空白 URL 脱敏修复与 `run.sh` `AEGIS_RUN_DIRECT_BINARY=1`）
  - 内核与引擎锁定：Xray `v26.11.9`（commit `676eaf66`，见 [owned-core-lock.json](../../../apps/browser/access-owned-core/owned-core-lock.json)），桌面 Chromium `158.0.8127.89`（见 [CHROMIUM_VERSION](../../../apps/browser/CHROMIUM_VERSION)）
- **继承规范**：[Access V1.0 冻结规范（修订 6）](spec.zh-CN.md)、[应用级回环入站合同](app-inbound-contract.zh-CN.md)、[macOS 应用级无认证入站 SDD](macos-app-inbound-sdd.zh-CN.md)、[macOS Access Options SDD](macos-access-options-sdd.zh-CN.md)、[macOS 与 iOS 对齐规格](macos-access-ios-parity-sdd.zh-CN.md)

---

## 1. 背景与差距矩阵（macOS vs iOS `f9f1dc481`）

在评审 [fork PR #469](https://github.com/quinn521/aegis-browser/pull/469) 并对比上游 `main` @ `f9f1dc481` 后，macOS Access 与当前 iOS 主线的能力差距、阻塞项及对应工单归纳如下：

| 领域 | iOS 主线（`f9f1dc481`）已落地状态 | macOS 当前状态（含 PR #469 `f13137f3`） | SDD 切片 | 关联上游工单 |
| --- | --- | --- | --- | --- |
| **Xray 测试执行信任** | 内嵌 `EmbeddedCore.xcframework` 同进程 `core.Dial`，无外部子进程 Gatekeeper 拦截 | 独立进程运行时写出临时 Mach-O；无 Developer ID / 公证 DMG 时经 `open -n` 启动触发 `syspolicyd` 拦截 | **Track T0**（无 DMG 签名测试合同）+ **Slice S4**（公证发行） | `#277`、`#271`、`#253`、`#209` |
| **类型化 Xray 配置与网页 WS/WSS** | 类型化生成器、结构白名单 `assertFailClosed`、256 项脱敏上限 | PR `#469` 已实现 4 种 VLESS 组合、WS/WSS 路由修复与脱敏，但存在 `patches-android/series` 冲突、1 处混合空白 URL 脱敏边界及待补 A89 浏览器矩阵 | **Slice S0** | `#253`、`#209` |
| **双向智能选路、网络环境与规则续传** | Chromium 158 PSL + GeoSite `20261203192555`；双向（大陆⇄境外）智能加速；`ipasn` 原连接地区自动检测与国家展示；`Range`/`If-Range` 规则断点续传、HUD 与扩围确认；跨源登录选路保持（`#502`） | 仅有单站手动意图与 Options M1–M2 存储骨架；无内建/可更新 GeoSite 双向引擎、无原连接地区检测、无跨源登录保持 | **Slice S1** | `#256`、`#212` |
| **扩展出站协议（E1/E2）与分享向量** | 已支持 8 种协议组合（含 `VMess` WS/HTTPUpgrade TLS、`Trojan` TLS、`Hysteria2` TLS），共用 `share-links` 向量并支持文本/扫码导入 | 仅 `vless://` 4 种组合（`reality_vision`、`vless_reality_grpc`、`vless_tls_vision`、`vless_ws_tls`）；`SelectedOutbound` 文件路径仍仅映射 2 种；缺 `VMess`/`Trojan`/`Hysteria2` | **Slice S2** | `#252`、`#244`、`#337` |
| **装包预设目录、密封凭据与计量门禁** | Debug/Alpha 装包即用多预设节点管理（选择/导入/删除/恢复 `#331`/`#333`）；内外 Beta 逐设备密封下发（`#487`）与计量节点独占 | 单节点测试编辑器；`AccessNodeSource` 抽象未拆出；Beta/Release 仅计量节点门禁与多预设目录未对齐 | **Slice S3** | `#254`、`#255`、`#257`（后置） |
| **账户用量、原标签重试与百站终验** | 5s/30s 用量刷新、退避、耗尽阻断、续额恢复已闭环；主线真机批次账本持续归因 | 受 `#165`/`#179` 稳定性前置与 `#271`/`#277` 默认 Gatekeeper 包阻塞，账户路径原标签单次重试、实时对账与最终同包百站待收口 | **Slice S4** | `#165`、`#179`、`#140`、`#159`、`#141` |

---

## 2. Track T0 · 无 DMG 签名 / 无公证环境下的 Xray 测试规格

> [!IMPORTANT]
> **证据边界（不可混用）**：Track T0 用于在无 Apple Developer ID 证书、无 Notarization 公证 DMG、且**不关闭系统全局 Gatekeeper（严禁 `spctl --master-disable`）**的前提下，完整执行 `MAC-1`（单元测试/合同测试）与 `MAC-2`（真实 Chromium 浏览器 + 真实 Xray 核心的 HTTP/HTTPS/WS/WSS 及 A89 四组矩阵验证）。T0 证据可关闭源码与协议层门禁（如 `#253` A89 开发授权回执），但**绝不替代** `#277` / `#141` 要求的 `MAC-3` 独立 Mac 默认 Gatekeeper 签名发行包验收。

### 2.1 根因与安全不变量核对

1. **进程加载与拦截根因**：
   - [access_internal_test_core_mac.cc](../../../apps/browser/overlay/chrome/browser/aegis/access/access_internal_test_core_mac.cc) 中的 `LaunchAccessInternalTestCoreMac()` 先校验 `xray` 字节与 `core-manifest.json`（由 [prepare.py](../../../apps/browser/access-owned-core/prepare.py) 依据 [owned-core-lock.json](../../../apps/browser/access-owned-core/owned-core-lock.json) 生成）的 `binarySha256` 一致，再在临时目录新建 `0700` 可执行文件写入字节并调用 `base::LaunchProcess`。
   - [run.sh](../../../apps/browser/scripts/run.sh) 默认执行 `open -n "$APP"` 经 Launch Services 启动 GUI 应用。此时进程责任链（Responsible Process）归属未公证的 `Aegis.app` 而非终端；在 macOS Sonoma / Sequoia+ 上，运行时新写出的未公证 Mach-O 带有 `com.apple.provenance`，若宿主不具备 `kTCCServiceDeveloperTool` 授权，`syspolicyd` 直接拒绝 `execve`（对应 `spctl --assess --type execute` 退出码 `3`）。
2. **所有权校验与签名解耦事实**：
   - [access_owned_listener_mac.cc](../../../apps/browser/overlay/chrome/browser/aegis/access/access_owned_listener_mac.cc) 的回环监听归属证明仅核对：`pid`、`ppid == getpid()`、`uid == geteuid()`、进程启动时间戳与 `127.0.0.1` 独占 TCP socket 实例（`SO_REUSEPORT == 0`），**不校验 Apple Developer ID 签名**。
   - [sign-chromium-app.sh](../../../apps/browser/scripts/sign-chromium-app.sh) 默认使用本机固定 GCSA 开发签名证书（并在明确设置 `AEGIS_MACOS_LOCAL_ACCEPTANCE=1` 且关闭 `is_official_build` 时支持指定本机开发证书），无 Developer ID / 公证即可完成本机 `.app` 整包签名（缺失证书时 fail-closed 不自动回退临时签名；完全无证书的纯隔离开发副本也可直接用 `codesign --force --deep --sign -` 对 `.app` 做临时签名，而不改动 `xray` 字节）。
   - **唯一强绑定约束**：若在测试中对 `xray` 二进制本身重签（改变 Mach-O `LC_CODE_SIGNATURE` 字节），必须同步更新测试 `core-manifest.json` 的 `binarySha256`，否则 `LaunchAccessInternalTestCoreMac()` 的 SHA-256 校验（`Status::kInvalidCorePin`）会在 `LaunchProcess` 前主动 fail-closed 拒绝启动。

### 2.2 三种合规无 DMG 测试执行模式

```mermaid
flowchart TD
    Dev["无 Developer ID / 无公证 DMG 开发与 CI 环境"] --> T0A["模式 T0-A：终端直接 exec 启动（日常开发与 A89 真浏览器首选）"]
    Dev --> T0B["模式 T0-B：本机 Developer Tools 授权 .app（复测 Launch Services 路径）"]
    Dev --> T0C["模式 T0-C：原生测试夹具与自动化套件（CI 与回归门禁）"]

    T0A --> Inherit["继承终端 kTCCServiceDeveloperTool 责任进程豁免"]
    T0B --> AppTCC["Aegis.app 持有本机 Developer Tools TCC 豁免"]
    T0C --> Harness["test_startup.py + Access GTest 套件 + browser_tests"]

    Inherit --> CoreOK["保持原始 core-manifest.json binarySha256 零改动启动 Xray"]
    AppTCC --> CoreOK
    Harness --> CoreOK

    CoreOK --> Receipt["产出 MAC-1 / MAC-2 回执（标记 executionTrust=dev-tcc-inherited）"]
    Receipt -. "严格隔离，不替代" .-> MAC3["MAC-3（#277 / #271）：默认 Gatekeeper 独立签名公证包验收"]
```

| 模式 | 适用场景 | 执行契约与命令规范 | 产出证据级别 |
| --- | --- | --- | --- |
| **T0-A：终端直接二进制启动（推荐）** | 本地真实浏览器交互、NetLog 抓包、A89 四组协议矩阵（HTTPS + WS + WSS） | 1. 确认宿主机终端（Terminal / iTerm2 / IDE 终端）已在「系统设置 → 隐私与安全性 → 开发者工具」启用。<br>2. 构建并完成本机 `.app` 签名：`bash apps/browser/scripts/sign-chromium-app.sh "$OUT/Aegis.app" "$OUT"`（使用本机固定 GCSA 证书或 `AEGIS_MACOS_LOCAL_ACCEPTANCE=1` 本机开发证书；完全无证书的纯临时开发副本可手动执行 `codesign --force --deep --sign - "$OUT/Aegis.app"`，不改动 `xray`）。<br>3. **绕过 `open -n`**，直接由终端 `exec` 拉起主进程以继承责任进程 TCC 豁免：<br>`"$OUT/Aegis.app/Contents/MacOS/Aegis" --user-data-dir="$TMP_PROFILE" --log-net-log="$TMP_PROFILE/netlog.json" --net-log-capture-mode=Default`<br>4. 在 [run.sh](../../../apps/browser/scripts/run.sh) 增加可选开发开关 `AEGIS_RUN_DIRECT_BINARY=1`：置位时跳过 `open -n` 直接 `exec "$binary" "${run_args[@]}"`，默认未设置（`0`）时仍保持 `open -n` 不变。 | `MAC-2`（开发授权真实浏览器回执） |
| **T0-B：Launch Services `.app` 本机授权** | 需要验证 Finder / Dock / `open -n` 启动生命周期、窗口激活与退出信号（如 `#141` SIGTERM / Menu Quit） | 1. 通过 [sign-chromium-app.sh](../../../apps/browser/scripts/sign-chromium-app.sh) 使用固定本机开发证书（或本机固定自签证书）签名 `$OUT/Aegis.app`。<br>2. 将该 `$OUT/Aegis.app` 加入本机「开发者工具」列表（重编译重签后若 CDHash 变化则重新刷新一次条目）。<br>3. 正常通过 [run.sh](../../../apps/browser/scripts/run.sh)（`open -n`）启动，保持 `xray` 原始字节与 `core-manifest.json` 不变。 | `MAC-2`（Launch Services 生命周期回执） |
| **T0-C：无界面核心契约与组件套件** | 本地快速迭代与 CI 自动化门禁 | 1. 独立核心启动与租约契约：先通过 [prepare.py](../../../apps/browser/access-owned-core/prepare.py) 产出锁定核心，再显式传入绝对路径运行 `python3 apps/browser/access-owned-core/test_startup.py /absolute/path/to/xray`（见 [test_startup.py](../../../apps/browser/access-owned-core/test_startup.py)，验证 [owned-core-lock.json](../../../apps/browser/access-owned-core/owned-core-lock.json) 摘要绑定及 held-open-stdin 拨号器屏蔽与监听租约移交回归）。<br>2. 原生真实核心与入站/隔离单测：运行 `"$OUT/access_local_core_manager_unittests" --aegis-owned-core-test-binary="$XRAY_BIN"` 与 `"$OUT/access_internal_test_core_mac_unittests" --aegis-owned-core-test-binary="$XRAY_BIN"`（覆盖真实核心 `core-manifest.json` 校验、stdin 配置管道、HTTP 204/CONNECT 就绪、故障与退出清理、多实例独立端口及日志脱敏），配合 `"$OUT/access_test_node_native_config_unittests"`、 `"$OUT/access_owned_listener_mac_unittests"`、 `"$OUT/aegis_access_unittests"`（含 `AccessSocks5InboundParserTest.*`、`AccessProxyRouteAdapterTest.*`）及 `"$OUT/access_route_pool_isolation_unittests"` 覆盖 SOCKS5 无认证 CONNECT、类型化配置与并发连接隔离。<br>3. 浏览器集成与 WebSocket 选路：在 `develop` 基线运行 `"$OUT/browser_tests" --gtest_filter="AccessOptionsBrowserTest.*:AccessBrowserRequestAdapterBrowserTest.*:AccessProxyingURLLoaderFactoryBrowserTest.*:AccessProxyingURLLoaderFactorySameFrameBrowserTest.*:AccessRestoredProxyRuleBrowserTest.*:AccessLoadingPredictorPrefetchBrowserTest.*"`；在含 PR `#469`（Slice S0）的分支上追加 WebSocket 回归套件 `AccessWebSocketConnectProxyBrowserTest.*:AccessWebSocketHstsBrowserTest.*`。 | `MAC-1`（自动化单测与浏览器组件回执） |

### 2.3 T0 强约束与禁止事项

1. **禁止篡改系统全局安全策略**：不得执行 `sudo spctl --master-disable`，不得修改 SIP 或系统信任根。
2. **禁止破坏 `binarySha256` 锁**：除非专门测试 `#277` 的预签名核心产物（此时必须由打包脚本成对生成签名后 `xray` 与新 `core-manifest.json`），日常 T0 测试一律使用锁定的原始 `xray` 二进制，确保 SHA-256 校验（`kInvalidCorePin` 门禁）原样执行。
3. **回执显式标注**：所有 T0 产出的验收 JSON / Issue 评论必须写明 `execution_mode: "T0-A (direct-binary-dev-tcc)"`（或 `T0-B` / `T0-C`），与 `#277` 的 `default-gatekeeper` 严格区分。

---

## 3. 分阶段 SDD 切片与详细规格

整体依赖与推进顺序如下：

```mermaid
flowchart LR
    T0["Track T0：无 DMG 签名 Xray 测试规程"] --> S0["Slice S0：PR #469 收口与 A89 四组矩阵 (#253 / #209)"]
    S0 --> S1["Slice S1：双向智能选路、地区检测与规则续传 (#256 / #212)"]
    S0 --> S2["Slice S2：E1/E2 扩展出站协议与共享向量 (#252 / #244 / #337)"]
    S2 --> S3["Slice S3：节点源抽象、预设目录与 Beta 计量门禁 (#255 / #254)"]
    S1 --> S4["Slice S4：#165/#179 清障 → 账户/重试 (#140/#159) → 公证包 (#271/#277) → 百站终验 (#141)"]
    S3 --> S4
```

---

### 3.1 Slice S0 · Fork PR #469 收口与 A89 四组浏览器验证（对应 `#253`、`#209`）

#### 目标与范围
完成 [fork PR #469](https://github.com/quinn521/aegis-browser/pull/469) 与 `origin/develop`（`32e9ef1a`）的合并对齐（保持分支历史不断链）、消除代码审查发现的日志脱敏边界缺陷，并在 Track T0-A / T0-C 下补齐完整的 A89 四组入出站真实浏览器证据（特别是修复此前 `eb84add6` 候选上网页 WS/WSS 走 `DIRECT` 的遗留缺口）。

#### 详细技术契约
1. **补丁序列对齐**：
   - 合并 `origin/develop@32e9ef1a` 后，将桌面补丁顺延为 `0614`–`0640`（位于 `0613-mac-site-content-language.patch` 之后），将 `apps/browser/patches-android/0362-access-align-shared-termination-contract.patch` 基于最新 [patches-android/series](../../../apps/browser/patches-android/series)（已含 `#444` 的 `0362`–`0366`）顺延重命名为 `0367-access-align-shared-termination-contract.patch`。
   - 重跑 27 个桌面补丁（`0614`–`0640`）与 Android `0367` 的干净树回放校验，确保与 18 个 overlay 文件零字节差异。
2. **混合编码空白下显式 URL 查询值脱敏修复（P3 边界闭合）**：
   - **问题定位**：在 [access_core_log.cc](../../../apps/browser/overlay/chrome/browser/aegis/access/access_core_log.cc) 的 `ProtectedValues::AddQueryValue` 中，当 DEV `node.json` 查询参数值含编码前导空白（如 `%20`、`+`、`%C2%A0`）紧跟字面量 ASCII 空格再接显式 URL（例如 `%20 https://secret.example/path` 或 `+ https://secret.example/path`）时，`form_decoded` 剥离空白后能命中 `StartsWithExplicitUrlScheme`，但 `raw` 仅剥离了 `%20` 后按 ASCII 空白截断，导致 `raw_token` 变成空串或 `+`，`FindRawQueryAuthority` 返回 `std::nullopt`，`AddBareQueryTarget` 只截取到 `"https:"` 提前返回，漏脱敏 `secret.example`。
   - **修复契约**：在 `form_decoded` 识别出 `form_literal` 后，先计算 `literal_offset = form_decoded.find(form_literal)` 在原始 `encoded` 中的精确字节偏移（复用 `PrefixBeforeDecodedOffset(encoded, literal_offset)`），对该后缀调用 `TrimEndpointWhitespace(...)` 后再以首个 `' '` 切出完整原始编码 URL token，执行 `FindRawQueryAuthority` 与完整 token 登记。
3. **PR 元数据对齐**：
   - 更新 PR `#469` 描述中过期的补丁区间（桌面 `0614`–`0640`、Android `0367`）与文件计数。
4. **可选开发脚本增强**：
   - 在 [run.sh](../../../apps/browser/scripts/run.sh) 支持 `AEGIS_RUN_DIRECT_BINARY=1`（见第 2.2 节 T0-A），不改变未设置该变量时的默认 `open -n` 行为。

#### 验收条件与回执
- `AccessCoreLogTest` 新增混合编码前导空白 + ASCII 空格 + `https://secret.example:8443/hook` 用例，断言明文、form 解码与百分号编码形式全部脱敏为 `[redacted]`。
- 执行 T0-C `browser_tests`（含 `AccessProxyingURLLoaderFactoryBrowserTest.*`、`AccessWebSocketConnectProxyBrowserTest.*`、`AccessWebSocketHstsBrowserTest.*`）验证 Chromium WebSocket 握手经 `ProxyService` 命中已登记回环端点，无 `DIRECT` 泄漏。
- 执行 T0-A 真实浏览器 **A89 四组矩阵**：`{TEST01 VLESS REALITY/Vision, SG01 VLESS WS/TLS} × {HTTP 入站, SOCKS5 入站}`，每组同时关联同一候选 SHA 的 NetLog 与受控源站收件，覆盖：① HTTPS 主文档、② 跨源子资源、③ 上传/下载、④ 明文 `ws://` 与加密 `wss://` 握手收发、⑤ 核心停止后零 `DIRECT` 泄漏（fail-closed）。

---

### 3.2 Slice S1 · 双向区域智能选路、网络环境自动检测与规则断点续传（对应 `#256`、`#212`）

#### 目标与范围
将 `#256` 原定的单向分类选路升级对齐至 iOS `f9f1dc481` 最新契约（[iOS 网络环境设置 SDD](ios-network-region-sdd.zh-CN.md)、[断点续传 SDD](ios-geosite-resume-sdd.zh-CN.md)、[立即更新与进度反馈 SDD](ios-geosite-update-ui-sdd.zh-CN.md) 及 `#502` 跨源登录保持，并包含 `#505` 慢网活跃 GeoSite 下载防误超时修复），复用 Chromium Network Service 请求级首包屏障。

#### 子切片与技术契约

| 子切片 | 核心规格与状态不变量 | 失败关闭（Fail-Closed）与隐私边界 |
| --- | --- | --- |
| **S1a · Chromium 158 PSL + 双向 GeoSite 规则引擎** | 打包锁定 GeoSite `20261203192555` 产物，基于桌面 Chromium `158` 同版 PSL 计算顶层 `site_for_cookies` / `top_frame_origin` 的可注册域（eTLD+1）。支持「手动 / 自动全量 / 自动按分类」与双向规则集（中国大陆访问 8 类境外网站 vs 中国大陆以外访问大陆网站，保留 Debian 等独立无方向规则兼容）。优先级固定：**安全/管理策略 → 本站显式 `BLOCK`/`ALLOW`/`OFF` 覆盖 → 跨源登录临时关联（S1d）→ 已批准的当前有效地区区域规则 → 默认 `DIRECT`**。 | 规则库未完成恢复、损坏或所命中方向尚未经用户确认批准时，决不自动静默启用新代理授权；已被本站保护绑定的站点在核心未就绪时阻断首包，零原连接泄漏。 |
| **S1b · 原连接网络环境自动检测与出口国家展示** | 普通 Profile 在「设置 → 网络加速」并列提供「网络环境」（自动检测 / 手动选择中国大陆或中国大陆以外）与「网站加速」。自动检测使用**完全独立于浏览器 Profile Cookie/缓存且绕过 Aegis 回环代理**的临时系统网络传输，请求 `GET /api/ipasn?include_location=1`（Dev/Alpha 走 `https://ip.erjinyi.com`，合规 Beta 走 `https://ip.gcsa.com`），总超时 `6s`，成功单调缓存 `180s`，普通失败冷却 `30s`，HTTP `429` 严格遵守 `Retry-After`（下限 `30s`）。归一化地区码按 iOS 判定表解析（`CN` 为大陆，`HK`/`MO`/`TW` 及有效两字母属地为大陆以外，仅原始 `CN` 无归一化时判为未知）。入口展示「国旗 + 本地化国家/地区名」，未知/手动/受限显示「🌐 全球」。网络变化（`NetworkChangeNotifier`）清除缓存并取消旧代次请求；自动换区且新方向规则已获批时仅提示一次轻提示。 | **零探测铁律**：冷启动、仅打开设置页、私密（Incognito/OTR）窗口、当前活动标签已开启本站代理/位置保护时，原连接探测请求数必须严格为 `0`。国家码仅驻留内存，不落盘、不进诊断日志、不写入规则批准账本。 |
| **S1c · 规则按需更新、HTTP 断点续传与扩围审阅** | 设置页提供常驻「立即更新 / 继续下载 / 重试」与行内/HUD 进度。每个普通 Profile 在独立缓存目录暂存最多 1 份临时 `geosite.dat`（上限 `16 MiB`），每写入 `256 KiB` 同步文件并原子替换检查点（保留期 ≤ `24h`）。续传前重新拉取并核验官方发布元数据与校验文件；持强 ETag 发起 `Range: bytes=N-` + `If-Range` + `Accept-Encoding: identity`，仅在精确匹配的单段 `206` 时追加，收到 `200`/`416` 时安全回退或重置；活跃慢速下载以停滞超时而非固定总时长误中断（对齐 `#505`）。完整落盘后校验长度、双 SHA-256、Ed25519 远端策略签名与版本水位。新增域名扩围需用户确认（扩围 > 32 项且无法安全审阅时阻断自动扩围并提示）。 | 临时未完成 DAT 文件严禁参与选路。多窗口共用同一 Profile 下载器并按任务代次隔离迟到回调；私密窗口不可读取或接手普通窗口续传。 |
| **S1d · 受保护站点的跨源登录（OAuth/SSO）选路保持** | 对齐 iOS `#502`（如 YouTube → Google Accounts 登录往返）：当已获准走代理的顶层页面在同一标签发起受信任跨源认证跳转及回跳时，在当前导航会话链内保持同一代理路由组与连接隔离键，避免登录页直连超时或回跳丢失选路；独立新标签直接打开该身份域名仍按其自身规则求值。 | 仅限同一标签显式导航链的受控认证往返；POST 表单不自动重放；关闭标签或切回 `OFF` 立即撤销临时关联。 |

#### 验收条件与回执
- 原生单测与模拟时钟测试覆盖 [iOS 网络环境设置 SDD](ios-network-region-sdd.zh-CN.md) 的 `A1`–`A12` 状态表（地区码归一化、180s TTL、30s/429 限流、私密与受保护页零探测、双向 24 组选路矩阵）及 [断点续传 SDD](ios-geosite-resume-sdd.zh-CN.md) 的 `DL-1`–`DL-3`（40% 断网续传字节精确、慢速活跃流持续完成、200/416 回退、Ed25519 验签与扩围阻断）。
- T0-A 真实浏览器验证：① 原连接与代理出口分属不同国家时，地区检测仍准确识别原连接且不经 Xray 核心；② 豆瓣、美团、YouTube、Wikipedia 双向智能选路及同 CDN 异组并发隔离（W1）；③ YouTube 跨源登录跳转与回跳全程命中 PROXY 且无 `DIRECT` 泄漏。

---

### 3.3 Slice S2 · E1/E2 扩展出站协议对齐与共享向量闭合（对应 `#337`、`#252`、`#244`）

#### 目标与范围
在 PR `#469` 类型化配置骨架之上，补齐锁定的 Xray `v26.11.9` 已编译但 macOS 尚未接通的现有节点协议（对齐 iOS [出口协议扩展 SDD](ios-egress-protocols-groups-sdd.zh-CN.md) 切片 E0–E2），并统一 `fixtures/access/share-links/*.json` 双端测试向量。

#### 详细技术契约
1. **统一节点模型与协议组合键**：
   - 将 [access_test_node.cc](../../../apps/browser/overlay/components/aegis_access/access_test_node.cc) 与 [access_test_node_native_config.cc](../../../apps/browser/overlay/chrome/browser/aegis/access/access_test_node_native_config.cc) 从仅 `VLESS` 扩展至 8 种已验证组合，保留 `reality_vision` / `vless_ws_tls` 兼容别名：
     - **E1（TCP 类 7 种）**：`vless.raw.reality`（Vision）、`vless.grpc.reality`、`vless.raw.tls`（Vision）、`vless.ws.tls`、`vmess.ws.tls`（v2rayN Base64 JSON，强制 `aid=0`，拒绝 `none`/`zero` 加密）、`vmess.httpupgrade.tls`（`aid=0`）、`trojan.raw.tls`（ALPN `http/1.1`，支持 `peer` 映射 `sni`）。
     - **E2（UDP 类 1 种）**：`hysteria2`（支持 `hysteria2://` 与 `hy2://`，强制 TLS `insecure=0`、ALPN `h3`，映射 `upmbps`/`downmbps`，标记 `requires_udp = true`）。
   - 同步升级 [access_local_core_manager.cc](../../../apps/browser/overlay/chrome/browser/aegis/access/access_local_core_manager.cc) 中 DEV 本地文件加载路径 `SelectedOutbound`，消除只认识 2 种旧枚举的分叉。
2. **结构白名单与失败关闭（`assertFailClosed` 等价校验）**：
   - 严禁透传原始用户 JSON；统一拒绝 `allowInsecure` / `insecure=1`、明文上游、`mux`、`fragment`、`proxySettings`、`sockopt.dialerProxy`、非空 `routing`、多出站及 `freedom`/`blackhole`/`dns`/`loopback`/`xdrive`。
3. **渠道准入门控（对齐 `#244` R1）**：
   - `kDev` 与启用内部能力的 `kAlpha` 准入全部 E1 + E2 8 种组合（文本粘贴与本机图片/相机二维码同入口解析，`8192` 字节单条上限）。
   - `kBeta` / `kRelease` 严格按 `specRevision 6` 及 `#244` R1 当前冻结准入表过滤（默认仅放行获批签入订阅协议，手动导入入口在 Browser 原生层 0 解析、0 激活）。
4. **脱敏清单同步扩展**：
   - [access_core_log.cc](../../../apps/browser/overlay/chrome/browser/aegis/access/access_core_log.cc) 新增对 VMess UUID、Trojan 密码、Hysteria2 `auth` / `obfs` 密码及 HTTPUpgrade 路径查询参数的收集与脱敏，保持 `> 256` 保护值时整行压制。

#### 验收条件与回执
- C++ 单测直接消费共享 `fixtures/access/share-links/*.json` 全量正反向量，与 Swift 解析结果 100% 一致；验证 `#252` 要求的文本/二维码等价及 Beta/Release 渠道 0 解析、0 激活负例。
- T0-C 使用真实锁定 `xray` 二进制对 8 种协议组合逐一执行配置加载、本机回环 TLS/QUIC 测试桩握手与日志脱敏回归。

---

### 3.4 Slice S3 · `AccessNodeSource`、装包即用预设目录与 Beta 计量门禁（对应 `#255`、`#254`，`#257` 后置）

#### 目标与范围
对齐 iOS `#331`、`#333`、`#487` 的节点来源分层与预设管理体验，在不阻塞 1.0 主线的前提下把多节点治理收口。

#### 详细技术契约
1. **`AccessNodeSource` 抽象（`#255`）**：
   - 抽离统一的 Browser 侧节点提供者接口：`kManualOrPresetProfile`（仅 Debug/Alpha）、`kDevMockFeed`（仅 Debug/Alpha 本地回环夹具）、`kMeteredSubscription`（签入订阅计量源）与 `kSealedBetaCatalogue`（Beta 密封目录）。
2. **Debug / 内部 Alpha 装包即用多预设节点管理（对齐 iOS `#331` / `#333`）**：
   - 在 `chrome://aegis/access-options` 支持已批准测试预设节点的装包读取、一键切换选择、自定义导入、单条删除与「恢复默认预设」，凭据存放于按渠道隔离的 macOS Keychain / 受保护存储，切换遵循“先停用或取得精确新代次 `INSTALLED_ACKED` + `DURABLE` 后切换”的原子发布屏障。
3. **Beta / Release 计量独占与密封目录门禁（`#254`）**：
   - `kBeta` / `kRelease` 构建在编译期与运行时双重禁止本地 `node.json`、环境变量覆盖、手动分享链接及未签名静态节点回退。
   - 签入订阅强制校验账户身份绑定（推广至准入协议的身份字段）；订阅拉取失败、配额耗尽或密封目录未获设备授权时，受保护站点在首包屏障处立即 fail-closed 阻断，绝不降级直连或借用旧缓存测试节点。
4. **D3 多 lane 策略组（`#257`）排期边界**：
   - 保持在 `Backlog / Post-1.0`，待 iOS `G1`–`G5`（`#236`–`#239`、`#243`）落地后复用其“自动检测 → 选定保持 → 确认故障才切换”的状态机；明确不使用 Xray 内置 `burstObservatory` / `routing.balancers` 作为产品路径。

#### 验收条件与回执
- 五渠道编译/运行矩阵（`debug`、`alpha`、`beta`、`stable`、`unknown`）单测与 Browser 集成测试通过，验证跨渠道 `access.db` `kConflict` 保护与 Beta 零静态回退。
- T0-A 验证 Alpha 预设节点选择/删除/恢复默认及真实出站连通，验证 Beta 模拟订阅失效/耗尽时首包 0 字节泄漏。

---

### 3.5 Slice S4 · 稳定性清障、账户/原标签闭环与默认 Gatekeeper 签名发行终验（对应 `#165`、`#179`、`#140`、`#159`、`#271`、`#277`、`#141`）

#### 目标与执行顺序
按严格前置依赖推进产品级 0.8.0 → 1.0.0 终验闭环：
1. **阶段 4A · 桌面渲染与首标签稳定性清障（`#165`、`#179`）**：
   - 闭合首标签 `DIRECT` 失败后偶发白屏（`#165`）与 Top Chrome WebUI `LayerTreeView::AddCallback` 崩溃归因（`#179`），消除 GUI 验收噪音。
2. **阶段 4B · 原标签重试与套餐用量闭环（`#140`、`#159`）**：
   - `#140`：在真实账户代理通路与本地核心通路统一验证失败页「通过代理重试」及已加载页工具栏开启后的单次安全 GET 重载（POST / 303 重定向方法合同保持不重放），以及普通 Profile 冷启动持久域名恢复。
   - `#159`：对齐工具栏气泡与 Polymer 设置页的额度展示（十进制精确字节字符串传输、可见 `5s` / 前台 `30s` / 后台停刷 / 失败 `15s`→`30s` 退避、私密窗口完全隔离），联合服务端 `#154`/`#157`/`#158`/`#194` 实测耗尽截止、自然跨日重置与续额后原标签直接重试恢复。
3. **阶段 4C · Developer ID 预签名核心与公证 DMG 交付（`#271`、`#277`，草稿 `#308`）**：
   - 在打包流水线使用 Developer ID Application（Hardened Runtime + 时间戳）独立预签名随包 `xray`，计算签名后 `binarySha256` 写入 `core-manifest.json`，再签名外层 `Aegis.app`、封装 DMG 并完成 Apple Notarization + `xcrun stapler staple`。
   - 运行时优先以只读预签名路径或保留公证票据的方式拉起核心，避免因重新写出未公证临时 Mach-O 破坏 Gatekeeper 评估；在未配置 Developer Tools 的独立干净 Mac 上通过默认 Gatekeeper（`spctl --assess` 通过 + 首次点击开启保护真实拉起 Xray）。
4. **阶段 4D · 最终同包百站与六类请求总验收（`#141`）**：
   - 锁定构建原子排他锁与真实产品/Chromium 树溯源回执（区分包装 workflow SHA 与包内源码 SHA）。
   - 在**同一个已签名公证的最终候选 DMG** 上，一次性绑定完成：六类请求（主文档、跨源资源、重定向、上传/下载、WS/WSS、跨源登录）、B4 五步故障恢复证据、菜单退出/SIGTERM 子进程与临时配置零残留，以及沿用 iOS 原始顺序的 100 站真实浏览器矩阵。

---

## 4. 上游 GitHub Issues 同步清单（`gcsagroup/aegis-browser`）

遵循仓库工单治理纪律：**完整保留历史检查项、历史失败记录与 HTML 状态锚点，不将开发态 T0 回执冒充默认 Gatekeeper 发行回执**，按以下矩阵同步上游 Issues：

| 工单 | 里程碑 | 已完成同步回执 | 核心更新内容 |
| --- | --- | --- | --- |
| [#337](https://github.com/gcsagroup/aegis-browser/issues/337) | `macOS 0.8.0` | **已新建工单**（[#337](https://github.com/gcsagroup/aegis-browser/issues/337)） | 补齐此前缺失的 macOS 专属工单：`feat(access-macos): 对齐 E1/E2 现有节点扩展出站协议（VMess、Trojan、Hysteria2）与预设节点目录`，覆盖 Slice S2 及 Alpha 装包预设衔接，双向关联 `#244`、`#252`、`#253`、`#255`。 |
| [#253](https://github.com/gcsagroup/aegis-browser/issues/253) | `macOS 0.8.0` | 顶部进度块 + [评论回执](https://github.com/gcsagroup/aegis-browser/issues/253#issuecomment-7454778129) | 同步 PR `#469` 最新绿灯候选 `f13137f3`、Android 补丁 `0362`→`0367` 变基项、`access_core_log.cc` 混合空白 URL 脱敏修复项，以及基于 Track T0-A/T0-C 先行闭环 A89 四组矩阵（含 WS/WSS）的执行计划。 |
| [#277](https://github.com/gcsagroup/aegis-browser/issues/277) | `macOS 0.8.0` | 顶部进度块 + [评论回执](https://github.com/gcsagroup/aegis-browser/issues/277#issuecomment-7454780005) | 明确划分 Track T0（终端继承 Developer Tools TCC 无 DMG 测试规程，解耦 `#253`/`#209` 开发验证）与本单 `MAC-3`（预签名 `xray` + 公证 `Aegis.app` 在独立干净 Mac 默认 Gatekeeper 下的发行验收）。 |
| [#209](https://github.com/gcsagroup/aegis-browser/issues/209) | `macOS 0.8.0` | 顶部进度块 + [评论回执](https://github.com/gcsagroup/aegis-browser/issues/209#issuecomment-7454781391) | 同步基线至 `f9f1dc481`，关联 Track T0 无 DMG 复测链路与 Slice S0（`#253`）A89 回执、Slice S2/S3（`#337`/`#255`）预设目录衔接顺序。 |
| [#256](https://github.com/gcsagroup/aegis-browser/issues/256) | `macOS 0.8.0` | [评论回执](https://github.com/gcsagroup/aegis-browser/issues/256#issuecomment-7454783145) | 将原 M2–M4 范围对齐至 iOS `f9f1dc481` 最新落地项：GeoSite `20261203192555` + Chromium 158 PSL、大陆⇄境外双向智能选路、`ipasn` 独立原连接地区自动检测与出口国家显示、`Range`/`If-Range` 规则断点续传与扩围确认、`#502` 跨源登录选路保持。 |
| [#212](https://github.com/gcsagroup/aegis-browser/issues/212) | `Access Service 1.0` | 顶部进度块 + [评论回执](https://github.com/gcsagroup/aegis-browser/issues/212#issuecomment-7454784436) | 记录 iOS `#335`（`f9f1dc481`）已完成双向选路、地区检测与断点续传合入主线，同步 macOS 子单 `#256` 的 S1a–S1d 对齐切片。 |
| [#252](https://github.com/gcsagroup/aegis-browser/issues/252) | `macOS 0.8.0` | 顶部进度块 + [评论回执](https://github.com/gcsagroup/aegis-browser/issues/252#issuecomment-7454785976) | 关联 Slice S2 新建的 macOS E1/E2 工单 [#337](https://github.com/gcsagroup/aegis-browser/issues/337)，明确从当前 `vless://` 4 组合扩展消费共享 `fixtures/access/share-links/*.json` 的 `vmess://`、`trojan://`、`hysteria2://` 向量及 Beta/Release 0 解析负例验收。 |
| [#244](https://github.com/gcsagroup/aegis-browser/issues/244) | `Access Service 1.0` | [评论回执](https://github.com/gcsagroup/aegis-browser/issues/244#issuecomment-7454791037) | 补充关联 [#337](https://github.com/gcsagroup/aegis-browser/issues/337)，统一按 `specRevision 6` / R1 准入表管控桌面与 iOS Beta/Release 出口协议放开。 |
| [#254](https://github.com/gcsagroup/aegis-browser/issues/254) | `macOS 1.0.0` | [评论回执](https://github.com/gcsagroup/aegis-browser/issues/254#issuecomment-7454792513) | 对齐 iOS `#331`/`#333`/`#487`（`f9f1dc481`）的渠道边界：Beta/Release 计量订阅与逐设备密封目录独占、首包屏障 fail-closed 零回退。 |
| [#255](https://github.com/gcsagroup/aegis-browser/issues/255) | `Backlog / Post-1.0` | [评论回执](https://github.com/gcsagroup/aegis-browser/issues/255#issuecomment-7454794325) | 同步 `AccessNodeSource` 四类来源分层及与 Debug/Alpha 装包即用预设管理（[#337](https://github.com/gcsagroup/aegis-browser/issues/337)）的衔接。 |
| [#140](https://github.com/gcsagroup/aegis-browser/issues/140) | `macOS 1.0.0` | [评论回执](https://github.com/gcsagroup/aegis-browser/issues/140#issuecomment-7454796127) | 同步基线至 `f9f1dc481`，固定 `#165`/`#179` 清障后经 T0-A 验证账户通路与本地核心原标签重试及冷启动恢复，最终汇入 `#141` 交付包。 |
| [#159](https://github.com/gcsagroup/aegis-browser/issues/159) | `macOS 1.0.0` | [评论回执](https://github.com/gcsagroup/aegis-browser/issues/159#issuecomment-7454797720) | 同步十进制精确字节传输、5s/30s/退避刷新与私密隔离合同，关联服务端 `#154`/`#157`/`#158`/`#194` 额度截止与续额恢复联调。 |
| [#141](https://github.com/gcsagroup/aegis-browser/issues/141) | `macOS 1.0.0` | 顶部进度块 + [评论回执](https://github.com/gcsagroup/aegis-browser/issues/141#issuecomment-7454799554) | 同步基线至 `f9f1dc481`，固定 Slice S4 收口链路（T0 开发验证不替代本单最终签名公证 DMG 同包六类请求 + 跨源登录 + 百站终验）。 |
