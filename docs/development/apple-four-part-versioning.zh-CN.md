# Apple 平台四段版本号映射（iOS / macOS）

[English](apple-four-part-versioning.md) · 简体中文 · [繁體中文](apple-four-part-versioning.zh-TW.md)

本文说明 Aegis 的四段产品版本 `A.B.C.N` 怎样写进 Apple 的 `Info.plist` 字段、tag 和更新源。iOS 和 macOS 的映射不同，原因是两者的分发渠道不同：iOS 走 App Store Connect，macOS 走 Sparkle 自更新。

## 1. 四段号的含义

| 段 | 含义 | 规则 |
| --- | --- | --- |
| `A.B.C` | 产品版本（主.次.修订） | 每段为不带前导零的十进制整数；升级要经过 PR 合入 |
| `N` | 构建序号 | 正整数，在同一平台内全局递增，不随 `A.B.C` 归零；被占用后不能复用 |

示例：`8.0.0.362` 表示产品版本 `8.0.0`、构建序号 `362`。

各平台的 `N` 是独立的序列：iOS 的占用键是 `(application, 'IOS', A.B.C, N)`（`scripts/release/product_delivery.py` `allocation()`），macOS 的 `N` 由 `macos-stable` 发布线自行保证递增。两个平台不需要使用相同的 `N`。

## 2. Apple 字段约束

| 字段 | Apple 文档要求 |
| --- | --- |
| `CFBundleShortVersionString` | 用户可见版本，要求是三段整数，例如 `10.14.1`；只能包含数字和点 |
| `CFBundleVersion` | 构建版本，一到三段整数；可以写更多段，但系统会忽略；缺少的段按 0 处理 |

来源：

- https://developer.apple.com/documentation/bundleresources/information-property-list/cfbundleshortversionstring
- https://developer.apple.com/documentation/bundleresources/information-property-list/cfbundleversion

结论：四段号不能原样写进这两个字段中的任何一个，必须拆分或换算。

## 3. iOS

### 3.1 映射

| 位置 | 值 | 示例（`1.1.0.201`） |
| --- | --- | --- |
| `MARKETING_VERSION` → `CFBundleShortVersionString` | `A.B.C` | `1.1.0` |
| `CURRENT_PROJECT_VERSION` → `CFBundleVersion` | `N`（单个整数） | `201` |
| 候选 tag（拟议，见 `docs/plans/ios-tag-delivery/SDD.zh-CN.md`） | `candidate/ios/vA.B.C.N-<alpha\|beta\|release>` | `candidate/ios/v1.1.0.201-beta` |
| 公开 tag（现有，由 GitHub Release 工作流生成） | `ios/<version>-<beta\|release>.<build>` | `ios/1.1.0-release.201` |

### 3.2 真源与校验

- 打包时 fastlane 用 xcargs 传入 `MARKETING_VERSION` 和 `CURRENT_PROJECT_VERSION`（`fastlane/lib/release.rb:398`）；`Info.plist` 中写的是 `$(MARKETING_VERSION)` 和 `$(CURRENT_PROJECT_VERSION)`。
- tag 交付时以 tag 为准。`apps/ios/project.yml` 的 `MARKETING_VERSION` 必须等于 `A.B.C`，否则拒绝，保证 marketing 版本只能经 PR 改动。
- `project.yml` 的 `CURRENT_PROJECT_VERSION` 只作本地构建默认值，不参与校验。
- `N` 必须大于已占用的最大值（high-water、历史 iOS tag 和 App Store Connect 上的最大 build 三者取最大）。

### 3.3 需要先做的调整

main 上的 `apps/ios/project.yml` 目前是 `MARKETING_VERSION: "1.2"`、`CURRENT_PROJECT_VERSION: 172`。1.1.0 正在 TestFlight 内测，尚未送审，所以 main 继续承载 1.1：先单独提一个 PR，把 `MARKETING_VERSION` 改为 `"1.1.0"`。迁移后的第一个 `N` 必须大于 `200`（run 历史中 1.1.0 的最大 build）、`172` 和 App Store Connect 上的最大 build；后者先用只读 Status 核实。

比较时按补零到三段处理（`product_delivery.py` 中 `allocation()` 已经这样规范化），所以 `1.1` 和 `1.1.0` 对应同一个占用键；但新写法统一使用三段。

## 4. macOS

### 4.1 映射

| 位置 | 值 | 示例（`8.0.0.362`） |
| --- | --- | --- |
| 源码常量 `kProductVersion` | `A.B.C.N` | `8.0.0.362`（`apps/browser/overlay/chrome/browser/ui/webui/help/aegis_github_update.h`） |
| 显示标签 `kProductVersionLabel` | `Ver A.B (N)` | `Ver 8.0 (362)` |
| 自定义键 `AegisProductVersion` | `A.B.C.N` | `8.0.0.362` |
| `CFBundleShortVersionString` | Chromium 内核版本，不是产品版本 | 测试样例 `158.0.8127.89` |
| `CFBundleVersion` | 由 `N` 换算，见 4.2 | `9000.3.62` |
| appcast `sparkle:shortVersionString` | `A.B.C.N` | `8.0.0.362` |
| appcast `sparkle:version` | 与 `CFBundleVersion` 相同 | `9000.3.62` |
| 发布 tag | `vA.B.C.N` | `v8.0.0.362` |

### 4.2 `CFBundleVersion` 换算

`apps/browser/scripts/macos_sparkle.py` `bundle_version()`：

```text
CFBundleVersion = (9000 + N // 10000) . (N // 100 % 100) . (N % 100)
```

- 输入必须是不带前导零的四段数字，`1 ≤ N ≤ 9999999`。
- 结果是三段整数，符合 Apple 对 `CFBundleVersion` 的要求，并随 `N` 单调递增，所以 Sparkle 按 `CFBundleVersion` 比较新旧时，顺序与 `N` 一致。
- 例：`N=349` → `9000.3.49`，`N=350` → `9000.3.50`，`N=362` → `9000.3.62`。
- 签名阶段要求 `CFBundleVersion == bundle_version(AegisProductVersion)`，不一致即拒绝（`macos_sparkle.py:133`）。

### 4.3 为什么不照搬 iOS 的拆法

- `CFBundleShortVersionString` 已被 Chromium 内核版本占用，产品版本只能放在自定义键里。
- Sparkle 用 `CFBundleVersion` 判断是否有更新，所以它必须随产品构建单调递增，且不能和 Chromium 构建号混用。
- 旧客户端 Ver 7.5（348）只识别仓库 Latest 中严格四段的 `v` tag，所以 tag 保留完整的四段号。

## 5. 两个平台对照

| 项 | iOS | macOS |
| --- | --- | --- |
| 四段号存放位置 | tag；`Info.plist` 中拆成两个字段 | `AegisProductVersion`、tag、appcast |
| `CFBundleShortVersionString` | `A.B.C` | Chromium 内核版本 |
| `CFBundleVersion` | `N` | `9000+N//10000 . N//100%100 . N%100` |
| 版本真源 | tag，并校验 `project.yml` 的 `MARKETING_VERSION` | `aegis_github_update.h` 的 `kProductVersion` |
| 触发 | 推送候选 tag（拟议） | `main` 上版本文件变更 |
| 递增要求 | `N` 大于 high-water、历史 tag 和 ASC 最大 build | 每次产品版本和第四段都要递增 |
| 新旧比较方 | App Store Connect / TestFlight（同一 marketing 版本内 build 必须更大） | Sparkle（比较 `sparkle:version`） |

## 6. 通用规则

1. 四段号各段都不带前导零，保证一个版本只有一种字符串写法。
2. `N` 一旦被占用（哪怕构建失败）就作废，不复用。
3. 写入 `Info.plist` 的字段必须满足第 2 节的 Apple 约束；完整四段号只放在 tag、自定义键或更新源里。
4. 修改 `A.B.C` 要走 PR，tag 或工作流输入不能凭空创造产品版本。

## 7. 未核实事项

- App Store Connect 是否要求 build 跨 marketing 版本递增。本方案按全局递增设计，因此不依赖这一点。
- Apple 对 macOS 非 App Store 分发的 `CFBundleShortVersionString` 使用四段 Chromium 版本是否有影响。现有 Chromium 系浏览器一直这样使用，本文不改变这一做法。
