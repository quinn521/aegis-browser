# iOS 封裝與 TestFlight

從合併到公開發佈的流程見 [iOS CD 總覽](ios-cd.zh-TW.md)，同號復原條件見[復原設計（簡體中文）](../plans/ios-delivery-recovery-sdd/SDD.zh-CN.md)。

倉庫提供的 `scripts/release/ios-runner.py` 簽名 runner 啟動入口已停用。即使已驗證 Admin，也會在讀取 payload、探測簽名金鑰、註冊或啟動 listener 前拒絕；沒有略過開關。佇列快照、唯一標籤與執行後的身分檢查不能保證簽名主機隔離。重新啟用必須另行實作並審查執行前授權或服務端 workflow 隔離；不得用手動註冊的共用或同標籤 runner 規避。本次只停用該原始碼入口，未變更任何現有主機、鑰匙圈或註冊；無憑據驗證、交付契約與唯讀查詢仍可用。

Alpha 固定僅供內部測試，原生匯出開啟 `testFlightInternalTestingOnly`，上傳後必須讀回 `INTERNAL_ONLY`。Beta 可供內外測試，禁止正式送審。Release 可用於各目的地，每個階段均明確選擇。上傳不會自動送審或公開發佈。

## cloud 預設與明確 manual 回退

簽發新的 Alpha、Beta 和 Release 套件前，請在 Actions 儲存庫變數或本機封裝環境中設定 `AEGIS_LINK_PRODUCTION_PORTAL`。填入正式 HTTPS 來源，使用小寫網域，可指定連接埠，不含結尾斜線、路徑、憑證、查詢參數或片段。缺少有效設定或主程式封存檔中的 `AegisLinkPortal` 與設定不符時，封裝會停止。復原交付時須保留原入口網站網址。

CLI、Fastlane、Simple/Full Actions 和 candidate tag 建立的新 iOS 套件預設使用 `cloud`。雲端簽章在獲准的自托管 macOS runner 使用 Xcode 27.2（build 27B52，`/Applications/Xcode.app`）和具 cloud-managed Distribution 權限的 ASC key，執行新的 archive→export，不匯入分發 P12。

需要回退時明確選擇：CLI 使用 `--signing-mode manual`，Fastlane 使用 `signing_mode:manual`，Actions 將 **Signing mode** 選為 **manual**。本機打包使用此明確回退。cloud 交付中斷後，先核對原回執與 Apple 狀態。已有上傳意向時只能唯讀核對。新格式標籤使用 **Simple → 恢复交付**，填寫原 run ID。若非 Tag 的 cloud IPA 已封存且能證明尚未開始上傳，原始碼、產物、Apple 狀態及防重傳檢查均通過後，可憑原交付回執選擇 **Full → Upload** 上傳同一份 IPA。只有決定改用 manual 重新封裝時，才選擇未占用的 build 與新 run ID。

簽章選擇僅用於新套件。Status/Wait 與既有套件的後續階段依原有身分與簽章回執運作；舊 manual 回執仍驗證憑證指紋與 profile。manual tag 使用[雲端簽章指南](ios-cloud-signing-poc.md#current-signing-default-and-manual-fallback)的來源綁定註解。

使用乾淨且已提交的原始碼、Ruby 3.3.6、鎖定的 Fastlane、Node 22.23.1、Python 3.11+ 與 Xcode。執行 `bundle install`，以 `./release ios plan` 讀取來源 SHA/tree 與原生輸入摘要。所有變更均需明確指定 `--profile`。

```sh
./release ios package --profile alpha --signing-mode manual --version 1.0.0 --build 6 --run-id ios-alpha-6
./release ios upload --profile alpha --version 1.0.0 --build 6 --run-id ios-alpha-6 --destination testflight --manifest-sha256 MANIFEST_SHA256
./release ios wait --profile alpha --version 1.0.0 --build 6 --destination testflight
./release ios status --profile alpha --version 1.0.0 --build 6 --destination testflight
```

範例編號僅供示意，實際先查 ASC，再選未使用的 build。`compliance`、`metadata`、`distribute` 必須保留原始 manifest 摘要、run ID 與完成的上傳記錄，重用同一產物。合規 JSON 需有明確布林答案、來源 SHA、原生輸入摘要及授權說明；中繼資料 JSON 僅允許語言別的 `description`／`whatsNew`，保留回饋聯絡資訊及其他語言。本地簽名不匯出私鑰、不改共用鑰匙圈 ACL，憑證資料不得進入 Git 或公開證據。

預設 cloud 使用 `AEGIS_APPLE_TEAM_ID` 和受保護的 ASC key：`AEGIS_ASC_KEY_ID`、`AEGIS_ASC_ISSUER_ID`、`AEGIS_ASC_KEY_BASE64`。僅明確選擇 manual 時匯入分發 P12 與 profiles。

明確選擇 `manual` 時，Actions 打包使用獲准的自托管 macOS。在 `aegis-ios-signing` 保留 team、憑證指紋和三份 profile 名稱變數，並設定加密 secrets：`AEGIS_IOS_DISTRIBUTION_P12_BASE64`、`AEGIS_IOS_DISTRIBUTION_P12_PASSWORD`、`AEGIS_IOS_APP_PROFILE_BASE64`、`AEGIS_IOS_SAFARI_PROFILE_BASE64`、`AEGIS_IOS_SHARE_PROFILE_BASE64`。二進位材料使用單行 Base64，打包後清理臨時鑰匙圈與 profiles；簽名材料不得進入日誌、Git、artifact 或上傳憑據環境。

Actions 的封裝與上傳統一使用 **iOS Delivery**；獨立保留 **iOS Release Validation** 自動無憑證驗證與 **iOS Coverage** 模擬器覆蓋率。直接由人員觸發交付、驗證或覆蓋率工作流程時，原發起者與重新執行者都須具有儲存庫 Admin 權限。受核准的 Bot 可用指定的 GitHub App 身分觸發允許的交付操作。Maintain/Write/Read 和權限未知均在受保護作業排隊前拒絕；GitHub 原生介面仍可能向 Write 顯示執行按鈕。本地流程驗證真實 token 使用者，runner 在簽章探測前驗證真實 CLI Admin。fork 交付入口維持停用。

操作依表單上的選項原文顯示。本地 CLI 維持原有介面。欄位、選項與執行步驟見[中英文操作指南](ios-delivery-actions.md)。

交付憑據保留包型、版本、build、原封裝 run、最新狀態 run、精確 attempt 與獨立固定的 manifest 摘要。憑據不提供權限，也不取代來源、成功生產者、完整性或防重複檢查。封裝與封存作業成功後，即使後續階段失敗，仍可用原套件回執複驗。其他階段的狀態回執須取自成功執行的 Summary。結果不明時先唯讀核對。推送 `candidate/ios/版本-profile.build` 仍只封裝至私有 Draft，不自動上傳 TF，正常 Draft 優先使用舊格式。舊格式只建立私有 Draft。新格式 `candidate/ios/vA.B.C.N-<channel>` 預設停用。啟用通道後，Admin 推送且原始碼和專案版本相符時才可上傳 TestFlight 並內部分發。Beta 外測須另行核准。見[操作指南](ios-delivery-actions.md)。先驗證來源與產物，再載入 ASC 憑證；外測 Beta Review 與正式送審仍須獨立授權。

上游合併前通過必需 CI；合併後追蹤新 main CI，重新測試託管 Fastlane、Actions、Tag→私有 Draft 三種方法及 Alpha/Beta/Release 三種封裝，下載驗證每份產物並讀回 TF 結果。外測 Beta Review 與正式送審不在自動驗收中執行。上游通過後僅停用 fork 的 iOS 入口，保留歷史與回復快照，不影響其他平台。完整設定、JSON 範例及復原步驟見 [iOS operations](ios-release.md)。

目前已驗證的 Apple 系統加密實作，在實際 Info.plist 中宣告布林值 `ITSAppUsesNonExemptEncryption=false`；匯出驗證會比對簽章 App 的同一宣告。加密實作或依賴變更後必須重新評估，歷史 IPA 維持原樣。驗收先讀回 TF 自動識別的 `usesNonExemptEncryption=false`，再考慮明確的合規更新。

候選標籤另受儲存庫規則保護。[限定規則](../../.github/ios-candidate-admin-ruleset.json) 僅涵蓋 `refs/tags/candidate/ios/**/*`，只有儲存庫 Admin 可建立、更新或刪除標籤。先將規則設為停用，透過 GraphQL 確認角色 ID 5 的 `repositoryRoleName=admin`，再啟用規則，並以實際的 Admin 權杖執行 `node scripts/ci/ios-operator.mjs --verify-candidate-tag-policy`。維持既有的例外角色與標籤範圍。交付流程信任已通過合併審查的 main 原始碼；共用 main 的審查規則由儲存庫另行管理。

## 本地自動準備簽名

在鎖定的 Ruby/Bundler 執行環境中執行 `python3 scripts/release/local-ios-signing.py --team "$AEGIS_APPLE_TEAM_ID" --certificate-sha1 "$AEGIS_IOS_CERT_SHA1" --unlock`。腳本從下載目錄讀取現有私密 ASC 設定和金鑰，只解析賦值、不執行 shell；以唯讀 Connect API 下載及校驗三份現有 App Store profile，安裝缺少的 profile。匯出名稱固定為 `Aegis-AppStore-App.mobileprovision`、`Aegis-AppStore-Safari.mobileprovision`、`Aegis-AppStore-Share.mobileprovision`，不加日期；三個產品渠道共用，遠端 profile 與 Bundle ID 名稱也沿用不含日期的命名。

`--unlock` 從憑證指紋相符的材料目錄讀取私密 `EXISTING-KEYCHAIN-PASSWORD.txt`，透過 macOS Security API 解鎖現有非登入簽名鑰匙圈，密碼不進入命令列、日誌、回執或 AI 介面操作。不更動登入／系統鑰匙圈、共用 ACL、分區或搜尋清單；既有私鑰授權仍由系統執行。缺失、衝突、符號連結、非私密輸入及驗證失敗均停止，不重試密碼或退回界面自動填寫。驗證回執位於 `.artifacts/ios-signing/app-store/signing-receipt.json`。

## Actions 精簡版與完整版

選擇 `iOS Delivery · Simple`，輸入版本與 build。新套件選擇產品與簽章模式，預設 cloud。

| 操作 | 結果 |
| --- | --- |
| Package | 產生 IPA、dSYM 與 manifest。 |
| Package and upload | 檢查 build 占用狀態，封裝後將同一份 IPA 上傳至 TestFlight。只有新發起且符合登記條件的 manual **Package and upload** 才能在 Apple 初查結果不明時繼續封裝，送出前仍須確認同號未被占用。復原作業遇到不明結果時只能唯讀核對。 |
| 恢复交付 | 上游 main 已登記的 manual **Package and upload** 中斷時，另填原登記的 run ID。在原簽署 Mac 判定能否補齊封存、續傳、重建或只能核對；已有上傳意向時只能唯讀查詢。 |
| Status | 依確切版本與 build 唯讀查詢 Apple，無須交付回執或舊產物。 |
| Wait | 唯讀等候處理，最多 30 分鐘。逾時則執行失敗，Summary 與狀態產物保留最後一次觀察結果，可用 Status 或 Wait 再查同一 build。 |
| Release Wait | 限上游 main 的 Simple。唯讀等候最多 30 分鐘，成功時為 GitHub Release 產生精簡 Apple 回執，其中 build ID 經雜湊處理，並排除原始上傳及測試群組紀錄。失敗或逾時不會產生發佈回執。 |

`iOS Delivery · Full` 呼叫同一 reusable workflow；既有套件上傳、說明、合規與分發均須提供該階段的完整交付回執。標準套件將原套件與上傳狀態分別保存為 Actions 產物。私有 Alpha 的原套件留在原簽署 Mac，external Beta 另存僅含交付紀錄的回執產物，不含 IPA。Admin、來源、producer/attempt、原始摘要與防重複校驗保留。詳見[完整操作指引](ios-release.zh-CN.md)。
