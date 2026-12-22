# iOS 持續交付

[English](ios-cd.md) · [简体中文](ios-cd.zh-CN.md) · 繁體中文

PR 合併至上游 `gcsagroup/aegis-browser` 的 main 後，先查看該次提交的 CI。交付前須確認上游同一原始碼 SHA 的品質檢查通過。管理員決定何時封裝或上傳 TestFlight，測試分發與公開發佈各自審核。[原始碼檢查](../../scripts/ci/ios-release-preflight.mjs)

## 自動觸發

- 一般分支推送與 PR 依各工作流程的儲存庫、分支和變更範圍執行驗證。開發 fork 無 CD：`ios-fork-access.yml` 僅保留 Access 契約與模擬器測試，上游專用 Alpha 自測封存隔離於 `ios-alpha-internal-archive.yml`；`ios-release-validation.yml` 檢查交付契約與適用的整合測試，其 `ios-archive` 與受保護的手動 **cloud-poc** 均僅允許規範上游 `gcsagroup/aegis-browser`（**cloud-poc** 會核對凍結的原始碼與 Admin，再封存並匯出雲端簽署的 Beta IPA，明確選擇 **upload** 後會實際上傳至 TestFlight 並等候 Apple 處理）。[Release Validation](../../.github/workflows/ios-release-validation.yml) · [Fork Access](../../.github/workflows/ios-fork-access.yml) · [Alpha Internal Archive](../../.github/workflows/ios-alpha-internal-archive.yml)
- iOS 的兩個排程只更新 GeoSite 資料，有變更時提出 PR。上游排程須先確認 fork 的舊工作流程已由管理員停用。共用的 Promotion Orchestrator 處理 fork develop 至上游 main 的原始碼合併及回流，不會啟動 iOS 交付。[fork 更新](../../.github/workflows/ios-geosite-refresh.yml) · [上游更新](../../.github/workflows/ios-geosite-refresh-upstream.yml) · [Promotion Orchestrator](../../.github/workflows/promotion-orchestrator.yml)
- 候選標籤有獨立的推送入口。Admin 在通過檢查的原始碼建立 `candidate/ios/<version>-<alpha|beta|release>.<build>` 後，自動封裝到私有 GitHub Draft，流程在草稿階段結束。候選標籤有獨立的保護規則。[Simple 與候選標籤](../../.github/workflows/ios-delivery.yml) · [標籤規則](../../.github/ios-candidate-admin-ruleset.json)
- 舊格式只建立私有 Draft。新格式 `candidate/ios/vA.B.C.N-<channel>` 預設停用。啟用通道後，Admin 推送且原始碼和專案版本相符時才可上傳 TestFlight 並內部分發。Beta 外測須另行核准。見[操作指南](ios-delivery-actions.md)。

## 人工交付階段

| 階段 | 入口、條件與結果 |
| --- | --- |
| 簽署與封裝 | Admin 在 Simple 或 Full 選擇產品、版本與未占用的 build。`Package` 產生 IPA、dSYM 和 manifest。`Package and upload` 將同一份新 IPA 上傳至 TestFlight。新套件預設使用 cloud，明確選擇 manual 才使用分發憑證和描述檔。 |
| 確認 Apple 處理結果 | Simple 的 `Status` 或 `Wait` 依確切版本與 build 唯讀查詢。build 有效且未過期、內測可用、分發至測試群組、已在裝置執行，各需對應的紀錄。`Release Wait` 在上游 main 為 GitHub Release 產生獨立的精簡 Apple 回執。 |
| 復原中斷的交付 | 已在 main 登記的手動簽署 **Package and upload** 從 **Simple → 恢复交付** 輸入版本、build 與原登記的 run ID。復原須使用原簽署 Mac。有上傳意向或 Apple 狀態不明時只能唯讀核對。cloud 交付中斷後，先核對原回執與 Apple 狀態。已有上傳意向時只能唯讀核對。新格式標籤使用 **Simple → 恢复交付**，填寫原 run ID。若非 Tag 的 cloud IPA 已封存且能證明尚未開始上傳，原始碼、產物、Apple 狀態及防重傳檢查均通過後，可憑原交付回執選擇 **Full → Upload** 上傳同一份 IPA。只有決定改用 manual 重新封裝時，才選擇未占用的 build 與新 run ID。 |
| 中繼資料、合規與測試分發 | Full 呼叫 Simple 的可重用工作流程。對既有套件進行寫入時，須提供完整交付回執及對應的輸入或測試群組。外測分發會要求 Beta App Review，須單獨授權。正式 App Store 送審是 Release 專用的本機操作。 |
| 公開 GitHub Release | Admin 從 Bot 控制器分別選擇預覽、發佈預發行版，或將既有預發行版升為穩定版。子工作流程只接受獲准的 App 代表原 Admin 觸發，核對 Release 原套件、上傳成功紀錄及最新有效的 `Release Wait` 回執。穩定版另須通過正式環境審核，沿用同一標籤和資產。GitHub 與 App Store 的發佈各自授權。 |

Alpha 僅供內部測試，上傳後核對 `INTERNAL_ONLY`。Beta 支援內外部測試，禁止用於正式環境及正式送審。Release 可用於各目的地，每個階段均須明確授權。Beta 與 Release 的 Apple 測試對象類型均為 `APP_STORE_ELIGIBLE`，產品身分以封存的 manifest 確認。[操作指引](ios-release.zh-TW.md) · [表單與回執](ios-delivery-actions.md) · [復原設計（簡體中文）](../plans/ios-delivery-recovery-sdd/SDD.zh-CN.md)

## 權限與驗收

Simple、Full、Bot 控制器、GitHub Release 子工作流程、開發簽署驗證與空白上傳預留清理都有 `workflow_dispatch` 入口。人工操作須驗證 Admin 權限，Bot 在獲准的控制器下以指定的 App 身分執行。Bot 的 **Package and upload** 成功後會自動觸發唯讀 **Wait**。GitHub Release 操作則先觸發 **Release Wait**，將該次 run ID 交給發佈工作流程。開發驗證會在專用 Mac 檢查 Development 簽章及 IPA。清理操作只會刪除 Apple 尚無 build、僅有一筆且沒有檔案、上傳日期或錯誤的 `AWAITING_UPLOAD` 預留。[Full](../../.github/workflows/ios-delivery-full.yml) · [Bot 控制器](../../.github/workflows/ios-delivery-bot.yml) · [Bot 設計](../specs/2026-11-17-ios-delivery-bot-design.md) · [GitHub Release](../../.github/workflows/ios-github-release.yml) · [開發驗證](../../.github/workflows/ios-development-verification.yml) · [清理空白預留](../../.github/workflows/ios-clear-empty-upload.yml)

離線矩陣涵蓋表單、runner 路由、候選標籤、復原、Apple 回執與發佈條件。使用實際簽署 Mac、上傳 TestFlight 並讀回狀態須另行核准。外部測試分發、正式送審與公開發佈也各自需要授權。[交付測試矩陣](../../scripts/release/test_ios_release_matrix.py) · [公開發佈紀錄與審核](ios-github-public-releases.md)
