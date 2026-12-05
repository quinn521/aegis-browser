> **2026-11-24 · 安全更新源码候选**　桌面 `158.0.8127.89`、Android `158.0.8127.92`。包含官方 Variations 输入校验修复 CVE-2026-134401；未标注已被利用。原 Ver 7.5 (344) 产物仍对应旧内核及原构建提交，不作为本候选验收。新版本编译、三平台签名和实机升级验收尚未完成；下次真实编译前递增产品构建号。

[English](./android.md) | [简体中文](./android.zh-CN.md) | [**繁體中文**](./android.zh-TW.md)

# Android 狀態：No-Go

本文只涵蓋 Android 瀏覽器目標。iOS 和 WebView 外殼不在目前產品範圍內。

## 目前證據邊界

Android 受保護站點建置需要獨立的非特權建置帳號，並設定 `AEGIS_ANDROID_PRIVATE_BUILD_ROOT`，指向註冊 Chromium 站點之外、建置帳號所有且權限為 `0700` 的既存目錄。產品指令碼、depot_tools 和 CIPD 核驗程式應位於建置帳號或受信管理員保護的目錄。複製與核驗期間持有站點鎖，編譯和產物摘要使用保留的私有原始碼及輸出，打包透過建置帳號儲存的記錄定位產物。舊 runner 啟用受保護產品建置前需要完成帳號隔離。

- Android 目前的核心版本與提交見 `ci-pins/android.json`，補丁輸入見 `patches-android/`。
- 預留 application ID 為 `com.gcsa.aegis`；預留不證明已經形成有效套件或 Play 身分。
- 2026-10-09 原始碼候選為 Ver 2.2 (144)，versionCode `2002000144`，含276個Chromium補丁與3個V8補丁。完整Chromium重放通過，與已驗證桌面原始碼僅有官方 `chrome/VERSION` 差異；共享Agent修復和桌面手勢的平台限制均保留，不會在Android開啟桌面手勢。APK建置、簽章、套件身分及實機驗收仍待完成。
- 目前沒有綁定身分的 APK 或 AAB。即使存在 `$HOME/Desktop/GCSA-aegis.apk` 之類的歷史檔案，也不能對應到目前原始碼，更不是 RC。
- v2 原始碼會解析全頁 Agent 分頁背後的公開網頁，並把目前頁面工作綁定到該文件。頁面擷取、去識別化、導覽失效和結果仍需實機驗收。
- v2 原始碼將處理程序層級遠端偵錯 latch 置於 Android DevTools HTTP/socket 啟動之前，並涵蓋延遲啟動。無痕 Profile 一旦觸發 latch，本處理程序內待處理和後續啟動都會被拒絕；實機驗證仍未完成。

在完成目前原始碼建置和真機驗收前，Android 維持 **No-Go**。

## 受保護協調目錄與私有建置前提

這些前提由打包窗口部署，`quinn` 仍是受信管理員。本次程式碼修改不設定 runner 帳號、站點、簽署路由或服務。FORMAL 私有建置必須先通過受保護的分帳號協調與 provider 准入，才允許複製、分配建置編號或建立簽署 spool。

受保護站點根目錄及其祖先須歸管理員 UID 0 所有，並與同步 UID 不同。這是明確的信任錨，不根據原始碼擁有者推定管理員身分；quinn 保留管理員權限，在打包窗口設定這些前提。可用管理員所有且 group/other 不可寫的根目錄，或管理員所有的 sticky 共用根目錄，以 sticky 語義保護管理員及 builder 所有的持久項目。`.aegis-cipd.lock` 須歸管理員或 builder 所有，保留原 inode，並授予 sync 使用既有 flock 所需的存取；若站點根目錄為管理員所有且非 sticky 的 `0755`，須在 `.gclient` 旁預先建立歸 `syncUid` 所有的單連結 `0644` `.aegis-android-sync-architecture`，供同步與檢出輪轉原位更新回執；分帳號情境還須在受保護的 Git 設定中將精確的 `$CHROMIUM_ROOT/src` 與 `$CHROMIUM_ROOT/src/v8` 路徑加入 `safe.directory`。只建立一個 `.aegis-producer-site-<32位小寫十六進位 siteId>`，歸非特權 builder 所有；sync 僅有讀取與遍歷權限，例如 `0755` 或配共用唯讀群組的 `2750`。協調目錄的 group/other 寫入權限會被拒絕。GTest 與各平台 candidate 共用其中的 `.aegis-ci-lock`，Android 另保留既有站點 flock。

管理員保護 `.aegis-android-site.json`，防止 sync 修改或替換：管理員所有、單連結一般檔案、group/other 不可寫。欄位為 `schemaVersion: 1`、`siteId`、`syncUid`、`buildUid`、`coordinationInode`、`lockInode`。持獨占站點鎖登記既有協調目錄及鎖 inode；builder UID 非零且不同於 sync。裝置號碼不固化，以允許原檔案系統重新掛載。已註冊站點缺失或替換註冊檔案、協調目錄或鎖時必須拒絕，繫結掛載別名同樣適用，不得退回 legacy。原始碼提供的中繼資料不能註冊站點或授權替換。

首次接納新版 candidate 前，管理員須核對兩個 checkout、保留的私有 job 與交付記錄中所有已分配或消耗的最大建置編號。持同一獨占鎖，把協調目錄內 builder 所有、group/other 不可寫的 `android-build-counter.json` 初始化為不低於這個已確認的單調下限（`{"schemaVersion":1,"number":<已確認最大值>}`）。不能用空的私有輸出作為零起點，也不能在遷移或重試時降低計數。舊 reservation 保留原名和卷綁定。如果 builder 無權移除根目錄內的舊 reservation，包括 sticky 語義的限制，退役在刪除 output/spool 前拒絕；由管理員持鎖遷移該標記後重試。真正的舊單帳號作業可繼續排空，無需私有根目錄；遷移前先停止接收舊格式的新作業。

Fork PR #444 負責正式 provider 及其與 APK 和 AAB 產出流程的整合。provider 須提供整數 `ANDROID_PRIVATE_INPUTS_API = 2` 及可呼叫的 `git`、`admit_android_sync`、`verify_android_private_deps` 和 `verify_android_private_gcs`。產品指令碼及預先設定的 `CUSTOM_CIPD_CLIENT` 須位於 builder 或管理員保護的儲存空間，使用離線封存時也適用。如果 provider 缺失或不相容、client 缺失，或准入缺失或無效，正式流程必須在建立 spool 前停止。獨立 CIPD 驗證仍可簽發 `tool-inventory` 回執。正式建置必須使用封存的 `build-inputs` 回執。

准入綁定已審閱的產品提交、受保護的 site ID、已註冊 donor 的 Chromium/V8 HEAD、原始碼裝置號碼與 inode、固定 Chromium 基線、x64 同步架構和設定及回執摘要。`gitDependencies` 將每個選定的遞迴 Git 相依項目表示為 `src/` 下的路徑及其完整的 40 字元提交 ID。V8 透過 `donorV8Head` 個別准入。快照僅複製已准入的 Chromium、V8 和相依項目修訂中的已追蹤項目，對照 Git blob 驗證檔案內容和符號連結目標，並對照 Git 模式驗證一般檔案的可執行位元。僅有 gitlink 不足以准入巢狀儲存庫。`gitDependenciesSha256` 必須與准入對應表的摘要一致。套用補丁後的私有 Chromium HEAD/tree 與 V8 tree 保留各自身分，相依項目和工具驗證使用已准入的 donor 身分。

provider 的 `generatedFiles` 清單必須恰好包含以下 hook 輸出及其預期 SHA-256 摘要。`gclient_args.gni` 的摘要還必須與 `gclientArgsSha256` 一致。

- `src/build/config/gclient_args.gni`
- `src/build/util/LASTCHANGE`
- `src/build/util/LASTCHANGE.committime`
- `src/build/util/MINIBRANCH`
- `src/gpu/config/gpu_lists_version.h`
- `src/skia/ext/skia_commit_hash.h`
- `src/gpu/webgpu/DAWN_VERSION`
- `src/gpu/webgpu/dawn_commit_hash.h`

Dawn 的 Linux amd64 和 arm64 Go 工具使用其固定版本的遞迴 DEPS 宣告。驗證 CIPD 內容時同時核對 Chromium 的 Dawn gitlink、Dawn 提交和 DEPS blob。

完整的 GCS 封存集合涵蓋 Clang、Clang runtime 和 Rust，以及 `chromium-nodejs` bucket 中的 Linux WebUI Node（`node-linux`，目的地為 `src/third_party/node/linux`）和 `node_modules`（`node-modules`，目的地為 `src/third_party/node/node_modules`）。驗證每個封存的目的地、bucket、物件名稱、generation、大小和 SHA-256，以及私有 payload 清單和摘要。個別驗證選定的 CIPD 套件實例及其內容。

正式 `build-inputs` 回執透過 `syncAdmissionSha256` 綁定完整准入記錄，同時綁定私有原始碼裝置號碼與 inode、產品和原始碼身分及建置 profile。在 builder 所有的 `origin.json` 中封存已驗證的輸入。原始碼驗證與 GN 使用封存的上下文。編譯結束後，記錄或計算保留產物摘要前，重新驗證原始碼、Git 相依項目、生成檔案、CIPD 和 GCS。交接保留產物時，使用已記錄的准入資訊和封存的 GCS 回執重新驗證生成檔案和 GCS payload。ARM64 仍可透過 QEMU 使用固定的 x64 工具。

打包透過 builder 所有的 registry 定位保留的 `android-build-*` job，讀取私有 APK/AAB 與符號並計算摘要；註冊站點的 `src/out` 用於生命週期管理。保留私有原始碼、輸出及 builder 所有的協調 provenance，直到套件已登記。只有封存套件成功登記後才可退役產物。私有作業缺少 `AEGIS_ANDROID_PRIVATE_BUILD_ROOT` 時，必須在公共輸出/spool 清理或釋放 reservation 前拒絕，私有清理中斷後也一樣。還原原私有根目錄與掛載後重試；持久清理證明保留到公共輸出、spool 和 reservation 全部清理成功。失敗、取消或中斷的作業繼續保留證據供核對。

若某個 APK 輸出鍵已有私有 registry 或 provenance 記錄，就不能在該鍵下重新建置或替換產物，也不能覆寫保留的 registry 或 provenance。請選擇一個符合安全命名規則、且為 `src/out` 的全新實體直接子目錄，並在建置、打包和狀態查詢中使用同一個 `OUT_DIR`，例如先執行 `OUT_DIR="$CHROMIUM_ROOT/src/out/AegisAndroid-2" pnpm --filter @gcsa-aegis/browser build:android`，接著將 `CHROMIUM_ROOT` 和 `AEGIS_ANDROID_PRIVATE_BUILD_ROOT` 保持為建置時的路徑，執行下列指令。

```bash
OUT_DIR="$CHROMIUM_ROOT/src/out/AegisAndroid-2" pnpm --filter @gcsa-aegis/browser package:android
OUT_DIR="$CHROMIUM_ROOT/src/out/AegisAndroid-2" pnpm --filter @gcsa-aegis/browser status --android
```

預設的 `status` 檢查桌面端。`status --android` 檢查保留的私有 APK 及其 Android 原始碼譜系。`OUT_DIR` 僅用於所選平台。
若外層指令碼已持有站台租約，請在儲存庫根目錄直接執行 `bash apps/browser/scripts/status.sh --android`，並將開啟的租約描述元傳給 Bash。

安全的 APK 名稱只能包含英文字母、數字、點、底線和連字號，必須以英文字母或數字開頭，最多 64 個字元，且不能包含 `..`。`AegisAndroidDelivery-*` 名稱保留給已獲准入的 AAB 路由。既有記錄、APK 和失敗的私有作業均須保留；選擇新輸出不會刪除它們。私有 APK 身分快照使用 Android 固定基線（pin）/版本與已封存輸入；這些快照僅供診斷，不構成編譯、裝置或發行驗收證明。

## 受支援的建置環境

Chromium Android client 不能直接在 macOS 或 Windows 上建置。S1 開發前期，`aegis-android-linux-arm64` runner 透過 QEMU 執行固定的 **Linux x86-64 工具鏈**（目標 ABI 為 `arm64-v8a`），後續切換到原生 x86-64 Linux 主機時沿用相同的版本與驗證（[runner 遷移](https://github.com/quinn521/aegis-browser/issues/383)）。切換前，兩種 runner 都須依 Chromium DEPS 核對已安裝的 Android 工具套件。本專案需要獨立的 Linux checkout，並符合：

- 至少 200 GB 可用磁碟空間；
- 足夠完成 Chromium 建置的記憶體；
- 精確固定的 Chromium 基線與補丁輸入；以及
- 不把現有 macOS checkout 重複用作 Android 建置樹。

## 站點維護、輪替與 S1 APK 建置

在已同步的 Android Linux 工作區，依[獨立工具驗證步驟](./android.md#verify-cipd-tool-payloads)核對固定的 CIPD 工具。

共用 runner 輪換原始碼時，站點維護與封裝皆使用相同入口。匯出 `CHROMIUM_ROOT`，在站點中準備獨立 Git 簽出目錄 `src.next`，再執行 `bash apps/browser/scripts/rotate-android-checkout.sh`。它與同步作業共用 `.aegis-cipd.lock` 獨占鎖。同步期間會拒絕輪換。成功後兩個目錄以原子方式交換，原簽出保留在 `src.next`。站點目錄與鎖檔應持續保留。

複製現有 APK 到分發目錄時，封裝帳號只需能讀取登記站點的鎖檔，可與工具盤點同時執行。從建置繼承的獨占鎖保持獨占。同步、編譯和輪換簽出目錄仍須獨占存取。

候選原始碼透過繫結掛載存取時，將 `CHROMIUM_ROOT` 指向包含 `.gclient` 的登記站點。候選建置在該站點持鎖，檢查 Chromium 和 V8 的 Git 索引後才套用修補程式。簽名套件登記後，若工具驗證仍持有讀鎖，清理作業最多等候五分鐘。

Actions 發布簽署交接資料前，編譯作業在持鎖期間按執行編號保留目前的簽出。簽署的套件完成登記並清理該次編譯輸出後，才開放輪替、同步與套用修補程式。若簽署取消，保留簽出，並在錯誤訊息中顯示執行編號供維護人員核對。升級時先停止接收舊格式的新作業，等執行中的編譯、簽署與套件登記自然結束。維護人員從原始封裝掛載點取得站點獨占鎖，依執行編號核對舊輸出、簽署交接目錄與套件登記紀錄，保留失敗作業的證據。核對完成後啟用站點層級的預留。操作員虛擬機簽署繼續使用獨立暫存區與既有交接流程。

同步時，Aegis 在 depot_tools 寫入 Git、CIPD 或 GCS 目錄前，逐層核對新檢出的 DEPS 所宣告的目的地。主機探測、設定探測與同步統一使用 PATH 上同一套完整的 depot_tools。Linux 的 CIPD 和 vpython3 使用相同架構。準備 wheel 時預設使用選定的 QEMU 啟動器，可透過 `AEGIS_VPYTHON_WHEEL_RUNNER` 個別指定。ARM64 runner 可透過 `AEGIS_ANDROID_GCLIENT_RUNNER` 指定同一個 x64 QEMU 啟動器。

輪替前，逐一對照登記的 Git 修訂驗證備用檢出的暫存區和已追蹤檔案，並核對已安裝的套件內容。共用 Git 物件快取應放在兩個檢出目錄之外。任一檢出仍登記關聯工作樹時，輪替會保留原目錄。輪替會核對兩個目錄名稱下的登記，並檢查 Git 工作樹路徑能否隨檢出移動。保留套件及其上層目錄的擁有者、群組、權限位元與 Linux POSIX ACL。Linux 桌面建置與原生 Access 測試在編譯期間持有同一把站點鎖。變更相依版本請使用持有獨占鎖的同步入口。繫結掛載輸出目錄或 V8 子樹時，runner 的掛載命名空間須能看到其原始父目錄。獨立卷可掛載在檔案系統根。

舊作業同時缺少站點回執及保留記錄時，首次清理會依套件記錄核對原編譯及打包作業。使用獨立簽名機的作業還須核對原交接卷上屬於該次執行的目錄。請保持兩個卷可用，直到清理完成。

輸出卷與簽署交接卷各自保存該次執行的標記，runner 重新啟動或重新掛載後仍可核對。若編譯在保留發佈後中斷，還原原始打包掛載設定，將 `GITHUB_RUN_ID` 設為失敗的執行編號，以可讀取 Actions 的帳號執行 `python3 scripts/release/android-delivery.py recover-failed-compile`。指令核對首次執行及其作業，確認編譯失敗且簽名尚未開始後釋放對應保留，保留建置輸出與交接目錄。簽名階段失敗仍須核對套件記錄。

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

舊 runner 只有 `x64` 記錄、缺少記錄或記錄未同時繫結簽出目錄與相依套件選擇時，升級後重新同步一次。更換簽出目錄、升級 Chromium pin 或變更相依套件選擇後也要重新同步。同步後套用固定的 Android 與 V8 補丁序列，再回到 runner 的一般 shell 執行下列建置命令。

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

`status --android` 會驗證各輸出目錄與 Android 原始碼譜系一致，並核對對應的 APK 產物。
Linux 容器的繫結掛載改名時，將 `CHROMIUM_SRC` 指向掛載目錄，`CHROMIUM_ROOT` 指向與建置程序共用的 gclient 根目錄。同步會在該根目錄記錄簽出身分，打包時使用同一把鎖。

一般 APK 與 App Bundle 關閉 Access Options。內部 Alpha 設定同時建置產品 APK、專用測試 APK 與測試伺服器支援 APK。內部 DEV 使用 `bash apps/browser/scripts/build-android.sh --internal-access-options debug`。

預設產品用 `pnpm --filter @gcsa-aegis/browser package:android` 產生側載套件 `apps/browser/dist/GCSA-aegis.apk`，啟動器名稱為 `GCSA-aegis`。內部設定使用 `out/AegisAndroidInternalAlpha` 或 `out/AegisAndroidInternalDebug`。
封裝會核對本機成功建置清單和 APK 摘要。清單缺失時，重新執行預設建置。

APK 建置從空的輸出目錄開始，直接呼叫 Chromium 固定版本的 GN 和 Ninja。舊輸出會封存到同層目錄，建置失敗時會還原舊輸出。

在專用裝置上執行產生的 Chromium launcher。它會安裝 `AegisAccessOptionsTest.apk` 與 `ChromiumNetTestSupport.apk`，並推送測試資料。專用測試 APK 會取代已安裝的 `com.gcsa.aegis`。

```bash
"$CHROMIUM_ROOT/src/out/AegisAndroidInternalAlpha/bin/run_aegis_access_options_test_apk" \
  --device "$ANDROID_SERIAL"
```

隨後用對應的產品 APK 在 arm64 實機驗證 A210-01/02，每份結果都記錄裝置、系統與 APK 摘要。

`android-access-options-admission` 的紀錄使用本次一般 APK。在隔離裝置安裝後開啟一般 HTTP(S) 分頁，開啟瀏覽器選單並確認「新增分頁」等標準選單項目已顯示。核對 Access Options 選單項目與對話框均未顯示，保留選單快照、裝置日誌與 APK 摘要。內部 Alpha 或 DEV 的專用測試結果另行記錄。

## 驗收條件

1. 在使用 x64 工具鏈的乾淨 Linux 原始碼目錄，從 Android 獨立固定基線精確重放 Chromium 與 V8 補丁序列，核對完整原始碼樹和產品版本。
2. 建置成功，並為各 APK/AAB 記錄根儲存庫 commit、Android pin、兩套補丁序列身分、runner 架構、工具鏈版本、GN profile、應用程式 ID、版本、ABI 及 SHA-256。
3. 驗證最終套件名稱、版本、啟動器名稱、圖示、權限、原生程式庫和簽署結構。
4. 在專用實機保留舊版資料，以原套件名稱和簽章安裝升級套件，核對資料相容、正常網頁、`chrome://aegis`與核心保護。首次安裝另用隔離裝置驗證，不透過解除安裝舊版規避升級相容問題。
5. 在實機驗證頁面擷取、文件綁定、去識別化、確認、導覽失效和結果處理。
6. 完成啟動、前後台、當機、儲存、升級和網路驗收，不能留下殘留程序或無法解釋的出站，並驗證延遲 DevTools 啟動不能繞過無痕處理程序 latch。
7. 內部候選通過與 Play 可發布仍是兩道獨立門禁。

## Play Store 邊界

Play 交付使用獨立的 AAB 工作流程（[Android CD 工單](https://github.com/gcsagroup/aegis-browser/issues/276) · [Play Store 準備情況](./play-store.zh-TW.md)）。恢復 CD 後以 `0.8.0` 驗證 `internal`，開發結束後以 `1.0.0` 發布到 `production`；簽署、上傳與安裝各自記錄實際結果。舊打包作業完成且套件已登記後，用新版工具執行 `retire-producer-output` 時，可將 `AEGIS_ANDROID_RETIRE_SOURCE` 指向原提交的乾淨檢出目錄；作業編號、原始碼提交和樹必須與封存記錄一致。

專案目前沒有生產 upload key、Play Console 應用程式、已上傳產物或獲准的 Data Safety 聲明。

## 刻意不做

- iOS 或 WebView 外殼
- 把 CDP 作為 Android 產品功能
- 把本機模型 sidecar 寫成 Android 承諾
- 在現有 macOS checkout 中建置 Android

相關公開文件：[Browser README](../README.zh-TW.md) 和 [fork 架構](./fork-architecture.zh-TW.md)。
