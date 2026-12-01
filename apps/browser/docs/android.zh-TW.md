> **2026-11-24 · 安全更新源码候选**　桌面 `158.0.8127.89`、Android `158.0.8127.92`。包含官方 Variations 输入校验修复 CVE-2026-134401；未标注已被利用。原 Ver 7.5 (344) 产物仍对应旧内核及原构建提交，不作为本候选验收。新版本编译、三平台签名和实机升级验收尚未完成；下次真实编译前递增产品构建号。

[English](./android.md) | [简体中文](./android.zh-CN.md) | [**繁體中文**](./android.zh-TW.md)

# Android 狀態：No-Go

本文只涵蓋 Android 瀏覽器目標。iOS 和 WebView 外殼不在目前產品範圍內。

## 目前證據邊界

- Android 目前的核心版本與提交見 `ci-pins/android.json`，補丁輸入見 `patches-android/`。
- 預留 application ID 為 `com.gcsa.aegis`；預留不證明已經形成有效套件或 Play 身分。
- 2026-10-09 原始碼候選為 Ver 2.2 (144)，versionCode `2002000144`，含276個Chromium補丁與3個V8補丁。完整Chromium重放通過，與已驗證桌面原始碼僅有官方 `chrome/VERSION` 差異；共享Agent修復和桌面手勢的平台限制均保留，不會在Android開啟桌面手勢。APK建置、簽章、套件身分及實機驗收仍待完成。
- 目前沒有綁定身分的 APK 或 AAB。即使存在 `$HOME/Desktop/GCSA-aegis.apk` 之類的歷史檔案，也不能對應到目前原始碼，更不是 RC。
- v2 原始碼會解析全頁 Agent 分頁背後的公開網頁，並把目前頁面工作綁定到該文件。頁面擷取、去識別化、導覽失效和結果仍需實機驗收。
- v2 原始碼將處理程序層級遠端偵錯 latch 置於 Android DevTools HTTP/socket 啟動之前，並涵蓋延遲啟動。無痕 Profile 一旦觸發 latch，本處理程序內待處理和後續啟動都會被拒絕；實機驗證仍未完成。

在完成目前原始碼建置和真機驗收前，Android 維持 **No-Go**。

## 受支援的建置環境

S1 開發前期，Android APK 使用上游 `aegis-android-linux-arm64` runner 建置。QEMU 執行候選版本固定的 Linux x86-64 工具鏈，目標 ABI 為 `arm64-v8a`。這是過渡建置方式，產出的 APK 可直接進入裝置驗收。後續使用原生 x86-64 Linux 試建同一候選，核對產物與裝置結果後切換預設建置機。[runner 遷移](https://github.com/quinn521/aegis-browser/issues/383)

切換前，兩種 runner 都須依 Chromium DEPS 核對已安裝的 Android 工具套件。候選報告分別記錄此項查核狀態、Git 依賴摘要與裝置結果。

預設與內部 APK 都從空的中間產物目錄開始建置。各本機設定在 `.aegis/previous-build.*` 保留一份舊建置樹，候選 CI 則保存在 `.aegis-ci/previous-build-*`。保存所需產物和日誌後，將提示中的舊建置樹移出建置磁碟，再從已有輸出的目錄重新建置。

獨立 Linux 原始碼目錄需要符合以下條件。

- 至少 200 GB 可用磁碟空間；
- 足夠完成 Chromium 建置的記憶體；
- 精確固定的 Chromium 基線與補丁輸入；以及
- 不把現有 macOS checkout 重複用作 Android 建置樹。

## 建置 S1 的四個 APK

將 `CHROMIUM_ROOT` 指向含有 `src/` 與 `.gclient` 的專用目錄，並在 `.gclient` 設定 `target_os = ['android']`。從原生 Linux shell 啟動同步。ARM64 runner 要將 `AEGIS_ANDROID_GCLIENT_RUNNER` 設為可執行 QEMU 包裝器的絕對路徑。它在 x86-64 Linux 使用者空間執行傳入的 `python3`、`vpython3` 和 `gclient` 及其參數，且 checkout 路徑與原生側一致。命令必須保留在同步啟動器的程序樹內，以便等子程序退出後才釋放鎖。原生 x86-64 Linux 可直接呼叫工具。Chromium DEPS 依 x86-64 使用者空間選擇 NDK、AAPT2 與 JDK。 vpython 快取和 checkout 路徑與原生 shell 共用。x64 wheel 代理使用連接埠 4174，可用 `AEGIS_ANDROID_X64_PYPI_PROXY_PORT` 調整。 啟動器先結束時，其餘工作程序預設有六小時完成。可用 `AEGIS_WORKER_COMPLETION_TIMEOUT_SECONDS` 設定正整數秒數。

```bash
set -e
export CHROMIUM_ROOT="${CHROMIUM_ROOT:?Set the dedicated Android checkout path}"
bash apps/browser/scripts/fetch-chromium.sh --android-sync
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

node apps/browser/scripts/write-build-identity.mjs --verify-android-set alpha
```

驗證指令會確認兩份建置清單使用同一份原始碼，並輸出產品提交和四個 APK 各自的 SHA-256。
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

1. 依 Android pin 與對應補丁目錄中的兩套序列核對完整原始碼樹及產品版本。
2. 為四個 APK 各自記錄儲存庫提交、核心 pin、補丁樹、runner 架構、QEMU 與編譯器版本、GN profile、應用程式 ID、版本、ABI 及 SHA-256。
3. 驗證最終套件名稱、版本、啟動器名稱、圖示、權限、原生程式庫和簽署結構。
4. 在專用實機保留舊版資料，以原套件名稱和簽章安裝升級套件，核對資料相容、正常網頁、`chrome://aegis`與核心保護。首次安裝另用隔離裝置驗證，不透過解除安裝舊版規避升級相容問題。
5. 在實機驗證頁面擷取、文件綁定、去識別化、確認、導覽失效和結果處理。
6. 完成啟動、前後台、當機、儲存、升級和網路驗收，不能留下殘留程序或無法解釋的出站，並驗證延遲 DevTools 啟動不能繞過無痕處理程序 latch。
7. 內部候選通過與 Play 可發布仍是兩道獨立門禁。

## Play Store 邊界

Play 交付使用獨立的 AAB 工作流程。恢復 CD 後以 `0.8.0` 驗證 `internal`，開發結束後以 `1.0.0` 發布到 `production`。簽署、上傳與安裝各自記錄實際結果。[Android CD 工單](https://github.com/gcsagroup/aegis-browser/issues/276) · [Play Store 準備情況](./play-store.zh-TW.md)

## 刻意不做

- iOS 或 WebView 外殼
- 把 CDP 作為 Android 產品功能
- 把本機模型 sidecar 寫成 Android 承諾
- 在現有 macOS checkout 中建置 Android

相關公開文件：[Browser README](../README.zh-TW.md) 和 [fork 架構](./fork-architecture.zh-TW.md)。
