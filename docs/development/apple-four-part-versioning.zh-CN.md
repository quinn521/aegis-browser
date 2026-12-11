# Apple 平台四段版本号映射（iOS / macOS）

[English](apple-four-part-versioning.md) · 简体中文 · [繁體中文](apple-four-part-versioning.zh-TW.md)

每个平台的三段产品版本 `A.B.C` 独立计数。新的 `A.B.C` 从 build 1 开始，同一版本内递增。主 App 的 `AegisProductVersion` 保存完整的 `A.B.C.N`。

| 字段 | iOS | macOS 过渡后 |
| --- | --- | --- |
| 产品版本来源 | `apps/ios/project.yml` | 桌面版本头中的 `kProductVersion` |
| `CFBundleShortVersionString` | `A.B.C` | `A.B.C` |
| `CFBundleVersion` | `N` | 编码后的 Mac 安装序号 `S` |
| 新包的公开 tag | `ios/vA.B.C.N-<channel>` | `vA.B.C.N` |

iOS 的开发起点是 `1.1.0 (48)`，主 App 写入 `1.1.0.48`。候选 tag 如 `candidate/ios/v1.1.0.48-alpha` 必须与工程的版本和 build 同时一致。历史工程值 `1.2 / 172` 来自开发构建。上传前在 App Store Connect 核对同一 iOS 版本的构建和待处理上传。构建号的实际占用以 Apple 的记录为准。[iOS 交付指南](ios-release.zh-CN.md)

macOS 在 `AegisChromiumVersion` 中独立记录 Chromium 内核版本。过渡计划先用 `v10.1.0.395`，再切到 `v0.8.0.1`。安装序号 395 编码为 `9000.3.95`，396 编码为 `9000.3.96`。编码公式是 `(9000 + S // 10000).(S // 100 % 100).(S % 100)`。桌面更新器沿用裸 tag 与仓库 Latest。桥接版沿用 Finder 短版本 `0.8.0`。[macOS 交付指南](macos-stable.zh-CN.md)

Apple 对两个标准字段分别定义了格式。[Short 版本](https://developer.apple.com/documentation/bundleresources/information-property-list/cfbundleshortversionstring) · [Build 版本](https://developer.apple.com/documentation/bundleresources/information-property-list/cfbundleversion)
