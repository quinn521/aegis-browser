# Apple 平台四段版本號對應（iOS / macOS）

[English](apple-four-part-versioning.md) · [简体中文](apple-four-part-versioning.zh-CN.md) · 繁體中文

每個平台的三段產品版本 `A.B.C` 獨立計數。新的 `A.B.C` 從 build 1 開始，同一版本內遞增。主 App 的 `AegisProductVersion` 儲存完整的 `A.B.C.N`。

| 欄位 | iOS | macOS 過渡後 |
| --- | --- | --- |
| 產品版本來源 | `apps/ios/project.yml` | 桌面版標頭中的 `kProductVersion` |
| `CFBundleShortVersionString` | `A.B.C` | `A.B.C` |
| `CFBundleVersion` | `N` | 編碼後的 Mac 安裝序號 `S` |
| 新套件的公開標籤 | `ios/vA.B.C.N-<channel>` | `vA.B.C.N` |

iOS 的開發起點為 `1.1.0 (48)`，主 App 寫入 `1.1.0.48`。候選標籤如 `candidate/ios/v1.1.0.48-alpha` 必須與專案版本及 build 同時相符。歷史專案值 `1.2 / 172` 來自開發建置。上傳前請在 App Store Connect 核對同一 iOS 版本的建置及待處理上傳。建置號碼的實際占用以 Apple 的紀錄為準。[iOS 交付指南](ios-release.zh-TW.md)

macOS 在 `AegisChromiumVersion` 獨立記錄 Chromium 核心版本。過渡計畫先用 `v10.1.0.395`，再切換至 `v0.8.0.1`。安裝序號 395 編碼為 `9000.3.95`，396 編碼為 `9000.3.96`。公式為 `(9000 + S // 10000).(S // 100 % 100).(S % 100)`。桌面更新器沿用無前綴標籤及儲存庫 Latest。橋接版沿用 Finder 短版本 `0.8.0`。[macOS 交付指南](macos-stable.zh-CN.md)

Apple 分別定義兩個標準欄位的格式。[Short 版本](https://developer.apple.com/documentation/bundleresources/information-property-list/cfbundleshortversionstring) · [Build 版本](https://developer.apple.com/documentation/bundleresources/information-property-list/cfbundleversion)
