# Apple 平台四段版本號對應（iOS / macOS）

[English](apple-four-part-versioning.md) · [简体中文](apple-four-part-versioning.zh-CN.md) · 繁體中文

本文說明 Aegis 的四段產品版本 `A.B.C.N` 如何寫入 Apple 的 `Info.plist` 欄位、tag 與更新來源。iOS 與 macOS 的對應方式不同，原因是兩者的分發管道不同：iOS 走 App Store Connect，macOS 走 Sparkle 自動更新。

## 1. 四段號的含義

| 段 | 含義 | 規則 |
| --- | --- | --- |
| `A.B.C` | 產品版本（主.次.修訂） | 每段為不帶前導零的十進位整數；變更須經 PR 合併 |
| `N` | 建置序號 | 正整數，在同一平台內全域遞增，不隨 `A.B.C` 歸零；一經佔用即不可重複使用 |

範例：`8.0.0.362` 表示產品版本 `8.0.0`、建置序號 `362`。

各平台的 `N` 是獨立序列：iOS 的佔用鍵為 `(application, 'IOS', A.B.C, N)`（`scripts/release/product_delivery.py` `allocation()`），macOS 的 `N` 由 `macos-stable` 發布線自行確保遞增。兩個平台不需要使用相同的 `N`。

## 2. Apple 欄位限制

| 欄位 | Apple 文件要求 |
| --- | --- |
| `CFBundleShortVersionString` | 使用者可見的版本，格式須為三段整數，例如 `10.14.1`；只能包含數字與句點 |
| `CFBundleVersion` | 建置版本，一到三段整數；可以寫更多段，但系統會忽略；缺少的段視為 0 |

來源：

- https://developer.apple.com/documentation/bundleresources/information-property-list/cfbundleshortversionstring
- https://developer.apple.com/documentation/bundleresources/information-property-list/cfbundleversion

結論：四段號不能原樣寫入這兩個欄位中的任何一個，必須拆分或換算。

## 3. iOS

### 3.1 對應

| 位置 | 值 | 範例（`1.1.0.201`） |
| --- | --- | --- |
| `MARKETING_VERSION` → `CFBundleShortVersionString` | `A.B.C` | `1.1.0` |
| `CURRENT_PROJECT_VERSION` → `CFBundleVersion` | `N`（單一整數） | `201` |
| 候選 tag（擬議，見 `docs/plans/ios-tag-delivery/SDD.zh-CN.md`） | `candidate/ios/vA.B.C.N-<alpha\|beta\|release>` | `candidate/ios/v1.1.0.201-beta` |
| 公開 tag（現有，由 GitHub Release 工作流程產生） | `ios/<version>-<beta\|release>.<build>` | `ios/1.1.0-release.201` |

### 3.2 真實來源與檢查

- 封裝時 fastlane 以 xcargs 傳入 `MARKETING_VERSION` 與 `CURRENT_PROJECT_VERSION`（`fastlane/lib/release.rb:398`）；`Info.plist` 中寫的是 `$(MARKETING_VERSION)` 與 `$(CURRENT_PROJECT_VERSION)`。
- tag 交付以 tag 為準。`apps/ios/project.yml` 的 `MARKETING_VERSION` 必須等於 `A.B.C`，否則拒絕，確保 marketing 版本只能經 PR 變更。
- `project.yml` 的 `CURRENT_PROJECT_VERSION` 僅作本機建置預設值，不參與檢查。
- `N` 必須大於已佔用的最大值（high-water、歷史 iOS tag 與 App Store Connect 上最大 build 三者取最大）。

### 3.3 需要先做的調整

main 上的 `apps/ios/project.yml` 目前為 `MARKETING_VERSION: "1.2"`、`CURRENT_PROJECT_VERSION: 172`。1.1.0 正在 TestFlight 內測，尚未送審，所以 main 繼續承載 1.1：先另提一個 PR，把 `MARKETING_VERSION` 改為 `"1.1.0"`。遷移後的第一個 `N` 必須大於 `200`（run 歷史中 1.1.0 的最大 build）、`172` 與 App Store Connect 上的最大 build；後者先用唯讀 Status 核實。

比較時補零到三段（`product_delivery.py` 中的 `allocation()` 已如此正規化），所以 `1.1` 與 `1.1.0` 對應同一個佔用鍵；但新寫法一律使用三段。

## 4. macOS

### 4.1 對應

| 位置 | 值 | 範例（`8.0.0.362`） |
| --- | --- | --- |
| 原始碼常數 `kProductVersion` | `A.B.C.N` | `8.0.0.362`（`apps/browser/overlay/chrome/browser/ui/webui/help/aegis_github_update.h`） |
| 顯示標籤 `kProductVersionLabel` | `Ver A.B (N)` | `Ver 8.0 (362)` |
| 自訂鍵 `AegisProductVersion` | `A.B.C.N` | `8.0.0.362` |
| `CFBundleShortVersionString` | Chromium 核心版本，不是產品版本 | 測試樣本 `158.0.8127.89` |
| `CFBundleVersion` | 由 `N` 換算，見 4.2 | `9000.3.62` |
| appcast `sparkle:shortVersionString` | `A.B.C.N` | `8.0.0.362` |
| appcast `sparkle:version` | 與 `CFBundleVersion` 相同 | `9000.3.62` |
| 發布 tag | `vA.B.C.N` | `v8.0.0.362` |

### 4.2 `CFBundleVersion` 換算

`apps/browser/scripts/macos_sparkle.py` `bundle_version()`：

```text
CFBundleVersion = (9000 + N // 10000) . (N // 100 % 100) . (N % 100)
```

- 輸入必須是不帶前導零的四段數字，`1 ≤ N ≤ 9999999`。
- 結果為三段整數，符合 Apple 對 `CFBundleVersion` 的要求，並隨 `N` 單調遞增，因此 Sparkle 依 `CFBundleVersion` 比較新舊時，順序與 `N` 一致。
- 例：`N=349` → `9000.3.49`，`N=350` → `9000.3.50`，`N=362` → `9000.3.62`。
- 簽名階段要求 `CFBundleVersion == bundle_version(AegisProductVersion)`，不一致即拒絕（`macos_sparkle.py:133`）。

### 4.3 為什麼不照搬 iOS 的拆法

- `CFBundleShortVersionString` 已被 Chromium 核心版本佔用，產品版本只能放在自訂鍵中。
- Sparkle 以 `CFBundleVersion` 判斷是否有更新，因此它必須隨產品建置單調遞增，且不能與 Chromium 建置號混用。
- 舊用戶端 Ver 7.5（348）只辨識儲存庫 Latest 中嚴格四段的 `v` tag，所以 tag 保留完整的四段號。

## 5. 兩個平台對照

| 項目 | iOS | macOS |
| --- | --- | --- |
| 四段號存放位置 | tag；`Info.plist` 中拆成兩個欄位 | `AegisProductVersion`、tag、appcast |
| `CFBundleShortVersionString` | `A.B.C` | Chromium 核心版本 |
| `CFBundleVersion` | `N` | `9000+N//10000 . N//100%100 . N%100` |
| 版本真實來源 | tag，並檢查 `project.yml` 的 `MARKETING_VERSION` | `aegis_github_update.h` 的 `kProductVersion` |
| 觸發 | 推送候選 tag（擬議） | `main` 上版本檔案變更 |
| 遞增要求 | `N` 大於 high-water、歷史 tag 與 ASC 最大 build | 每次產品版本與第四段都要遞增 |
| 新舊比較方 | App Store Connect / TestFlight（同一 marketing 版本內 build 必須更大） | Sparkle（比較 `sparkle:version`） |

## 6. 通用規則

1. 四段號各段都不帶前導零，確保一個版本只有一種字串寫法。
2. `N` 一旦被佔用（即使建置失敗）即作廢，不重複使用。
3. 寫入 `Info.plist` 的欄位必須滿足第 2 節的 Apple 限制；完整四段號只放在 tag、自訂鍵或更新來源中。
4. 修改 `A.B.C` 須經 PR，tag 或工作流程輸入不能憑空產生產品版本。

## 7. 未核實事項

- App Store Connect 是否要求 build 跨 marketing 版本遞增。本方案採全域遞增設計，因此不依賴這一點。
- Apple 對 macOS 非 App Store 分發的 `CFBundleShortVersionString` 使用四段 Chromium 版本是否有影響。現有 Chromium 系瀏覽器一向如此使用，本文不改變這一做法。
