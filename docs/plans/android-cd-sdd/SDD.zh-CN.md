# Aegis Android 持续交付设计（SDD）

**待评审 · 2026-12-16**　[quinn521/aegis-browser#529](https://github.com/quinn521/aegis-browser/pull/529) 只修订本文和[中文](../../development/android-github-public-releases.zh-CN.md)、[英文](../../development/android-github-public-releases.md)发布指南。下文区分源码已有能力与 D1–D6 的拟议改动。托管检查、生产配置、签名、真机和 Play 结果均待核验。

## 交付顺序

按 [gcsagroup/aegis-browser#276](https://github.com/gcsagroup/aegis-browser/issues/276) 推进。人工恢复 CD 与启用自动化分别决策。

1. **开发优先。** [gcsagroup/aegis-browser#210](https://github.com/gcsagroup/aegis-browser/issues/210) 和 [gcsagroup/aegis-browser#258](https://github.com/gcsagroup/aegis-browser/issues/258) 以 fork 已合入的 S1 实现为起点，先验收同一提交的四份 APK 和真机结果（D3）。过渡期用上游 `aegis-android-linux-arm64` 和 QEMU 运行固定的 Linux x86-64 工具。迁往原生 x86-64 Linux 前，优先在 fork 的 hosted x64 Larger Runner 试编同一候选，对照包身份、ABI、GN 配置、各包摘要和设备结果。调度、验包和分发仍归上游。[候选](../../../.github/workflows/chromium-candidate.yml#L92-L100)与[交付](../../../scripts/release/runner.rb#L5-L23)当前均选自托管 Linux。
2. **恢复 CD 后人工验证 Alpha `0.8.0 (1)`。** 先按 D5 查占用。坐标可用时，核对上游 ARM64 runner 的 `AEGIS_ANDROID_EXPERIMENTAL_ARM64=true`，从通过检查的 `main` 构建 arm64 AAB，选用 Actions 独立签名，记录 SHA/tree、上传证书、AAB 摘要（SHA-256）、制品 ID 和回执。用打包回执将同一包上传为 `internal` 草稿，核对旧版保留情况并等待 `VALID`。用上传回执执行 Full `distribute`，读回在发版本码，记录测试员加入内测后的安装结果。[首轮运行](https://github.com/gcsagroup/aegis-browser/actions/runs/45948336891)已取消，无 AAB 可沿用。
3. **开发完成后提交 Release `1.0.0`。** 核对现行生产版本和升级顺序，经版本 PR 提交更高未用码。在上游 `main` 构建并验签 Release AAB，按上一步留证。上传 `internal` 草稿，核对 `VALID` 后走生产审批。首次发布显式 `submit` 到 `production`，读回在发版本并验证安装，有旧版时保留数据验证升级。分阶段放量仅用于符合条件的后续更新。

## 源码基线

| 核对对象 | 已有能力与差异 |
| --- | --- |
| [上游 main · 1720631c](https://github.com/gcsagroup/aegis-browser/tree/1720631c466f318fbda1e4a3a657dab285d7e6f5) | [交付后端](https://github.com/gcsagroup/aegis-browser/blob/1720631c466f318fbda1e4a3a657dab285d7e6f5/.github/workflows/android-delivery-backend.yml) 已分开编译、签名、登记和清理。[上游打包脚本](https://github.com/gcsagroup/aegis-browser/blob/1720631c466f318fbda1e4a3a657dab285d7e6f5/scripts/release/android-delivery.py#L213-L246) 直接使用现有检出目录，尚无 fork 的站点锁、输出预留和私有快照路径。[构建入口](https://github.com/gcsagroup/aegis-browser/blob/1720631c466f318fbda1e4a3a657dab285d7e6f5/apps/browser/scripts/build-android.sh#L10-L17)尚无内部 Alpha APK 选项。 |
| [fork develop · 4c7d41fb](https://github.com/quinn521/aegis-browser/tree/4c7d41fb8077e6ad24c2738f48d5aa67431ed439) | [quinn521/aegis-browser#444](https://github.com/quinn521/aegis-browser/pull/444) 已于 12 月 5 日（UTC）合入 fork。[后端](../../../.github/workflows/android-delivery-backend.yml) 以 `AEGIS_ANDROID_DELIVERY_SITE` 绑定站点，清理时核对 `producer_site`。受信单账号与登记的分账号路径并存。上游晋升与生产站点切换均需独立证据。 |
| 本地 PR 基线 `102c8ee5` | 相对 fork 仅三份 Markdown。两端的交付入口、版本元数据、计划解析及 Play 客户端一致。 |

### 现行入口与权限

[操作者校验](../../../scripts/ci/android-operator.mjs)和[准入检查](../../../scripts/ci/release-preflight.mjs)将交付限定在上游 `gcsagroup/aegis-browser`（ID `1348409663`）的 `main`，核对工作流、事件、运行、原操作者和重试者。交付要求 `AEGIS_ANDROID_RELEASE_ENABLED`，编译另需 `AEGIS_ANDROID_RELEASE_RUNNERS_READY`，公开发布另需 `AEGIS_ANDROID_GITHUB_RELEASE_ENABLED`。各开关均须恰为 `true`。

| 管理员入口 | [计划解析](../../../scripts/release/android-delivery-plan.py)与执行范围 |
| --- | --- |
| [Simple](../../../.github/workflows/android-delivery.yml) | Package、Package and upload、Status、Wait、Release Wait。打包并上传只写 Play `draft`，Alpha、Release 默认 `internal`，Beta 默认 `beta`。 |
| [Full](../../../.github/workflows/android-delivery-full.yml) | Package、Upload、Status 或 Full JSON。打包、候选 `draft` 和查询的目标填 `version(versionCode)`，新包显式选产品。Upload 用打包回执，默认轨道同 Simple，覆盖默认值须用 JSON。`distribute` / `submit` 用上传回执。 |
| [Bot](../../../.github/workflows/android-delivery-bot.yml) | 首次运行在 `aegis-android-bot` 核对管理员，[固定 App](../../../scripts/ci/android-delivery-bot.mjs) 派发 Simple，打包并上传后追加 Wait。公开预览、prerelease、stable 只接受 Release，先跑 Release Wait，再派发[公开发布工作流](../../../.github/workflows/android-github-release.yml)。Full 由管理员直接运行。 |

**源码准入。** [现行质量门](../../../scripts/ci/promotion-quality.mjs)取上游 `main` 同 SHA 的最新 `push` 运行，要求 `quality.yml` 的 `quality`、`quality-gate` 及 `secret-scanning.yml` 的 `gitleaks` 成功。

**固定源码。** 仅手动 Simple Package 可填 `expected_source_sha`，准入时必须等于受保护分支 tip。签名和登记时须距准入不足 96 小时，若 `main` 快进，候选须仍为祖先。两步都复核原管理员、run/attempt、SHA/tree、产品版本、原检查和[当前撤销清单](../../../scripts/ci/android-package-revocations.json)。App 的 `approved_source_sha` 不能取得这项例外。普通打包、后续 Play 写入和公开发布仍要求当前 tip，主线前移即停止旧包晋升。

### 状态、证据与恢复

| 阶段 | 进入下一步的依据 |
| --- | --- |
| 编译 → 签名 | [新包操作](../../../scripts/release/android-delivery.py#L39-L40)包括 `package`、`package-upload`、`draft`，仅 attempt 1。编译作业不接收签名口令，构建 `chrome_public_bundle`，记录 Chromium/V8 树和未签名包摘要，Release 另带原生符号。`actions` 在 `aegis-release-android` 验交接、签名并封存。 |
| 签名 → 登记 | [`record`](../../../scripts/release/android-delivery.py#L1372-L1485) 从成功的首次 `package` 作业下载 `android-package-<run>-1`，核对作业与制品 ID、外层 ZIP 摘要、`package.zip` 中的[清单和 AAB](../../../scripts/release/android_package_archive.py)、证书、包名、版本和调试标志。登记读回后，编译机才可 `retire`。清理失败告警。 |
| 登记 → GitHub 候选草稿 | Full `draft` 重新打包，准入前 `candidate/android/<version>-<profile>.<versionCode>` 须指向本次源码。[`draft`](../../../.github/workflows/android-delivery-backend.yml#L337-L377) 在 `aegis-android-draft` 导入包，每次写入资产前复核 tag 和草稿 ID，最后下载全部资产验摘要。 |
| 登记 → Play 草稿 | [`store`](../../../.github/workflows/android-delivery-backend.yml#L296-L337) 导入原包并保留 `imported.zip`，复核管理员与 tip 后取 `aegis-play` 凭据。[上传](../../../scripts/release/android-delivery.py#L1585-L1597)仅限首次尝试。检查测试轨道后登记 `upload-start`，确认目标码查询为 `NOT_FOUND`，保留测试轨道已完成的发布，上传 AAB、写草稿并提交 edit，登记 `upload-result` 和轨道快照。 |
| 处理状态 | `query` 只依赖 `admission`，在 `aegis-play` [只读查询](../../../scripts/release/android-status.py)。Status 查一次，Wait / Release Wait 轮询上限为 600 秒，未达 `VALID` 则失败。[客户端](../../../scripts/release/android-play.py#L58-L103)将 `generatedApks` 的 404 映射为 `NOT_FOUND`，无下载 ID 为 `PROCESSING`，有 ID 为 `VALID` / `COMPLETE` 并计算构建身份摘要。查询不验证包来源。草稿、处理完成、轨道在发和实际安装分别取证。 |
| 公开发布 | [发布器](../../../scripts/release/android-github-release.py#L169-L276)核对 App 首次派发回执、当前 SHA/tree、Release 包、成功上传和最近 30 分钟内判定为 `VALID` 的 Release Wait。核验 tag ruleset 后可发 prerelease。stable 须在 `aegis-android-github-production` 以 `publish <plan SHA-256>` 审批，计划绑定包与状态制品 ID/摘要、运行、Play 身份、公开资产和 Release ID，重算一致才可发布。仅晋升同一 tag 和 Release，保持 `make_latest=false`。 |

[现有回执](../../../scripts/release/android-delivery-receipt.py)用两个运行 ID 区分阶段。`aegis-android-v1` 中两者相同表示打包，不同表示分次上传。同次上传用 `aegis-android-v2` 加 `:draft`。

- **登记失败。** 仅打包运行的签包作业成功后，可用 **Re-run failed jobs** 从原制品恢复 `record`。已登记则比对并重发回执。制品过期、冲突或结果不明时按 D6 对账。
- **分次执行。** Full [重新导入](../../../scripts/release/android-delivery.py#L1488-L1549)原包。要求[原打包运行](../../../scripts/release/android-github-release.py#L111-L142)首次尝试已结束（`success` 或 `failure`），且签包作业成功。核对原 run/job、当前 `main` 的 SHA/tree、制品和清单摘要。`upload-start` 和 `upload-result` 均不存在时才能单独 Upload。改轨前另验[上传证据](../../../scripts/release/android-github-release.py#L145-L160)，要求意图与结果匹配，且原上传运行及 `store` 作业均在 attempt 1 成功。

## 缺口与方案

### D1 夜间 Alpha 候选（G1）

现有交付由管理员发起。单次编译上限 4,320 分钟，拟由 `android-cd.yml` 每日 UTC 18:00（新加坡次日 02:00）选一次最新 tip，也允许管理员手动发起。

1. **选取。** 仅选择版本 PR 明确授权夜间 Alpha 使用的坐标。核对受保护 `main`、D5 占用、撤销清单及现行质量门，另要求同 SHA 的 `platform-plan`、`platform-gate` 和计划选中的作业成功。重复 SHA、已占用、撤销或检查未通过均记录原因并退出，已有交付转只读对账。
2. **授权。** 拟增 `automatic` 准入。绑定合入该 tip 的唯一 PR、最后获批的 head、合并者和至少一名独立批准者、检查 run/attempt、控制器与子运行、精确输入及 SHA/tree。合并者和批准者在合并及准入时均须为管理员，历史证据缺失则转人工。扩展操作者、计划和预检校验。定时选择器只读，受保护的控制器用固定 App 派发 Simple。签名前、登记前及写入前复核身份、撤销、96 小时上限和当前 tip，沿用 Environment 审批。
3. **互斥。** 后端共用 `aegis-release-<repository>`，`cancel-in-progress: false` 不能保证保留等待者。拟在控制器派发和进入后端队列前，由 Simple、Full 和 App 共用原子租约，绑定仓库、持有者 run/attempt 和代次。自动任务遇人工待办或租约被占即跳过，禁止挤占人工队列或取消在途任务。子运行继承并校验租约后重查 tip、版本和既有意图，每次写入复核持有者和代次。仅持有者可释放。
4. **跟踪。** 现有 [Bot 轮询](../../../scripts/ci/android-delivery-bot.mjs#L87-L159)有时限，派发前须登记唯一意图，收到子运行 ID 后持久保存并异步续查至终态。超时或响应丢失按 D6 对账，队列空闲不能证明未派发。
5. **范围。** 仅 `Alpha / actions / Package and upload`，强制独立签名 VM，D2、D3 和 D5 均通过才可写 `internal` 草稿。默认在 Wait 后停止。若另行启用内测分发，须等待上传运行成功，验证设备回执、`VALID` 和管理员对该包及测试名单的明确授权，再由独立运行走 `aegis-android-distribute` 完成 `internal` 并读回。现有 Bot 不会派发 Full，扩展前由管理员手动分发。禁止自动扩大名单、跨轨或公开发布。

### D2 正式构建输入与签名（G2）

fork 已有 [API 2 provider](../../../apps/browser/scripts/ci/candidate.py#L37) 和[站点选择](../../../apps/browser/scripts/ci/android_cipd.py#L1094-L1146)。正式切换由构建负责人验收，自动候选依赖切换完成。

- **站点。** 先停接旧任务，盘点两个检出目录、私有作业、预留及输出。按[部署前提](../../../apps/browser/docs/android.zh-CN.md#L24-L31)分离 sync / builder UID，保护注册文件、协调目录和锁 inode，站点外私有根目录 `AEGIS_ANDROID_PRIVATE_BUILD_ROOT` 由 builder 独占（`0700`）。独占锁下初始化 `android-build-counter.json`，不得低于已消耗的最大值。该计数器只管构建候选，Play 版本另按 D5 管理。
- **输入。** 拟对正式 APK、Chromium candidate 和 AAB 同时禁用单账号回退。持独占锁校验站点、`ANDROID_PRIVATE_INPUTS_API = 2`、受信 `CUSTOM_CIPD_CLIENT` 和同步准入，通过后才允许复制、分配候选构建号、创建输出或交接槽。校验产品提交、Chromium/V8、Git 依赖、生成文件、CIPD 和 GCS，按 profile 封存 [`build-inputs`](../../../apps/browser/scripts/ci/android_build_snapshot.py)，编译及交接复核。`tool-inventory` 仅证明工具清单。将输入摘要关联到包和审批计划，准入失败不占 Play 码。
- **签名。** fork [编译与交接](../../../scripts/release/android-delivery.py#L919-L1070)持站点独占锁，Actions 编译完成时登记输出预留，阻止同步、轮换和补丁改写。未固定源码且未配置独立签名机时，Actions 在同一 runner 签包，[暂存签名输入](../../../scripts/release/android-delivery.py#L1227-L1276)及首次登记取用 bundletool 时持共享锁。固定源码的 Actions 包[必须用独立签名 VM](../../../scripts/release/runner.rb#L33-L52)（ARM64、受限 runner group、不同 runner ID），交接区编译侧可写、签名侧只读。签名机校验私有 bundletool、复制并复算 AAB 和符号摘要后使用上传密钥。分账号构建与签名隔离分别验收。
- **本地例外。** `operator-vm` 仅限固定源码的手动 Simple Alpha Package。`vm-handoff` 占用版本码并保存未签名交接摘要，[运维 VM](../../../scripts/release/android-vm-package.py) 在本地核验并封存 `package.zip` 和 `receipt.json`。此路线止于本地验包，不能接续 Play 或公开发布。

### D3 真机门禁（G3）

现有后端未要求真机结果。拟设 `device-gate`，首期用一台专用 arm64 真机，runner 标签 `aegis-android-device-<runner-name>`，无签名及 Play 凭据。按 fork [构建配置](../../../apps/browser/scripts/android-build-profile.sh#L125-L143)和 [S1 清单](../../../TODO.md#L56-L61)分开验收。

1. **开发验收。** 使用已审阅的 fork 候选或晋升后的源码。[ARM64 主机](../../../apps/browser/scripts/build-android.sh#L80-L91)需 `AEGIS_ANDROID_ALLOW_ARM64_HOST=1`。同一 SHA 分目录构建默认和内部 Alpha 产品 APK，后者以 `--internal-access-options alpha` 另产出 `AegisAccessOptionsTest.apk` 与 `ChromiumNetTestSupport.apk`。用生成的 [`run_aegis_access_options_test_apk`](../../../apps/browser/docs/android.zh-CN.md#L123-L137) 安装测试包并推送数据，保留 instrumentation 逐例 JUnit。测试包会替换 `com.gcsa.aegis`，隔离清场后装对应产品 APK，验证 A210-01/02 的渠道、普通与无痕窗口作用域、旧会话撤销。内部 Alpha 验只读入口，普通 APK 在 HTTP(S) 标签确认标准菜单可见且入口、对话框均隐藏。导入、激活和 Profile 绑定另验。
2. **发行冒烟。** [AAB 构建](../../../apps/browser/scripts/build-android.sh#L277-L338)与内部测试配置分开。各档 AAB 均关闭内部 Access Options，Alpha、Beta 构建 Access core，Release 走 stable 配置并产出符号。拟由隔离签名 VM 按登记摘要取回 AAB，用固定版 `bundletool build-apks --mode=universal` 和上传密钥生成测试包，取出 `universal.apk` 单独封存。核对来源、签名和摘要，验证启动、首页、设置、Agent 入口可用且内部 Access Options 隐藏。此包仅验证上传前行为。测试轨道分发后由已加入的账号另验 Play 安装包、应用签名和保留数据升级，升级设备禁止安装替换包。
3. **强制执行。** 当前 `store.needs = [admission, record]`。拟将 `device-gate` 加入 `needs`，同步修改 `if` 和[对应断言](../../../scripts/ci/tests/android-release.test.mjs#L77-L82)。Actions 新包（含仅打包）登记后用封存制品验机。设备回执独立绑定制品 ID、包摘要、同 SHA 的 S1 证据和本包冒烟结果，不依赖 `retire` 清理的目录。`package-upload` 须登记和验机均成功。Full 的 `upload`、`distribute`、`submit` 允许 `record=skipped`，门禁仍须执行，按原包 ID 和摘要验证已封存的设备回执。门禁跳过或失败均不得取 Play 写凭据，查询保持独立。
4. **判定。** 记录设备型号、系统与补丁级别、ABI、runner、工具链、Chromium pin、GN 配置、包身份和各摘要。每例最多重试一次，保留首败与重试，抖动需复核。拟在 `scripts/ci/android-device-quarantine.json` 登记隔离项，须有工单、负责人和到期日，核心用例不得隔离。离线、证据缺失或隔离过期均阻断。

### D4 轨道晋升与 Android vitals（G4）

**现行能力。** [Full 测试轨道规则](../../../scripts/release/android-delivery-plan.py#L180-L212)限定 Alpha 仅走 `internal`，Beta 和 Release 可选 `internal` 或 `beta`。`distribute` 进入 `aegis-android-distribute`，与 `submit` 一样在改轨前查询 `generatedApks`，要求客户端判定为 `VALID`。[测试轨道更新](../../../scripts/release/android-play.py#L176-L221)接受 `userFraction` 字符串（`0 < f < 1`，最多四位小数，末位非零），发送数值并置 `inProgress`，保留已有的 `completed` 发布。省略比例即 `completed`，合并保留版本码。[跨轨分发](../../../scripts/release/android-delivery.py#L1598-L1622)按上传时留存的目标轨道版本码核对。无关的未完成发布或版本码冲突会阻断。

**生产限制。** 仅 Release 可通过 `aegis-android-submit` 显式 `submit` 到 `production`，固定 `completed`，拒绝 `userFraction` 和 `inProgress`。客户端只写目标版本码，提交前须另核对现行版本和替换范围。

**更新方案。** 生产分档需扩展计划解析、授权、执行器和客户端，仅在原提交门禁内允许 `inProgress` 与比例，增加快照、版本保留、冲突拒绝和提交后回读。按 [Tracks 资源](https://developers.google.com/android-publisher/api-ref/rest/v3/edits.tracks) 和 [Play 分阶段发布条件](https://support.google.com/googleplay/android-developer/answer/6346149) 核实应用、轨道和更新资格，客户端接受参数只证明能构造请求。

| 产品 | 拟采用的路径（同一产品复用一次上传） | 最短观察期和授权 |
| --- | --- | --- |
| Alpha | `internal` 草稿 → `completed` | 按 D1 单独授权，仅限内测 |
| Beta | Full JSON 上传 `internal` 草稿，完成内测后在 `beta` 更新到 20% → 50% → `completed` | 每档至少 24 小时，逐档审批 |
| Release | 上传 `internal` 草稿并验包。符合条件的生产更新走 1% → 5% → 20% → 50% → `completed`，跳过 `beta` | 依次至少 24、24、48、48 小时，每步生产审批 |

Beta、Release 仅对符合条件的更新分档。首档审批核对更新资格、设备结果、基线和轨道快照。Release 草稿只验包，内测通过另需分发及安装回执。每档从读回目标状态起算，后续扩量和完成均须通过观测门禁及管理员审批。上线前须安排覆盖观察期的发布窗口。`main` 前移或制品到期即冻结推进并通知管理员，禁止自动转全量。

#### 拟议观测规则

依据 Reporting API v1beta1 discovery（revision `20261214`）核对 [Crash 查询](https://developers.google.com/play/developer/reporting/reference/rest/v1beta1/vitals.crashrate/query)和 [ANR 查询](https://developers.google.com/play/developer/reporting/reference/rest/v1beta1/vitals.anrrate/query)。只读作业 `vitals` 使用独立环境 `aegis-android-vitals` 和 OAuth 范围 `https://www.googleapis.com/auth/playdeveloperreporting`，不复用上传凭据。授权范围上线前实测。

1. **查询。** 按应用查询，以 `versionCode` 过滤，分别读取 `userPerceivedCrashRate`、`userPerceivedAnrRate` 及各自的 `distinctUsers`。整体单查，手机另筛 `deviceType=PHONE` 按 `deviceModel` 分组。显式设置 `userCohort`，Beta 观察 `APP_TESTERS`（主动加入应用测试的用户，排除 Android 测试版），Release 观察 `OS_PUBLIC`（公开发行的 Android 系统版本）。两种视图均无法精确隔离 Play 轨道或本档新增用户，须标明跨轨混用风险。
2. **完整性。** 只用 `DAILY`（`America/Los_Angeles` 自然日，按当地日界处理夏令时）和 `HOURLY`（UTC 整点）。区间左闭右开，排除切档所在的不完整桶。分页取全，分别检查两个指标集的 `freshnessInfo`，要求对应粒度的 `latestEndTime` 不早于所需结束时刻。以指标集、视图、版本码、维度和起止时间识别每行。缺页、缺必需行、重复行、超时或数据滞后均挂起，不补零。用户数为各指标在该桶内的舍入值，禁止跨桶、指标、机型或视图相加或推算去重人数。
3. **日样本。** 每日复查。除满足最短时长，24 小时档还须覆盖洛杉矶上一完整日，48 小时档须覆盖最近两个完整日，均须落在本档内。每天每项整体样本至少 500 人。按机型、日期和指标分别判定，至少 100 人才比较阈值，其余单列。整体或预先指定的重点机型样本不足、任一指标没有可判定机型均延长观察。达到最短时长的 3 倍仍缺数或不足，保持原档并通知管理员复核或停发。
4. **阈值。** 参考 [Android vitals](https://developer.android.com/topic/performance/vitals) 的用户感知不良行为阈值，拟要求每日整体崩溃率低于 1.09%、ANR 率低于 0.47%，达样本量的手机机型两项各低于 8%。
5. **相对变化。** 首档前选定上一稳定版的 Play 版本码，按同一视图取最近 7 个完整日，每天每项整体样本至少 500 人。分别固定两项整体日率的中位数作为基线。候选每日每项整体比率还须 ≤ 对应基线的 1.2 倍或增幅 ≤ 0.1 个百分点。基线不足或任一日超标即冻结推进，转人工复核，禁止滚动窗口自动消除告警。逐日判定、样本和相对阈值均为项目提案。
6. **小时预警。** 每 6 小时逐桶检查最近 24 小时内属于本档的完整 UTC 小时。任一整体指标在单小时内达到 500 人且超过对应整体阈值的 2 倍，立即冻结推进并请求 D6 暂停。小样本只标记观察，缺数冻结推进并告警。小时信号不能授权扩量。
7. **审批。** 预览固定策略版本、查询范围、基线、样本、逐桶结果、设备证据、当前轨道与目标状态、比例和版本码。按 D6 封存独立的 Play 计划摘要。批准后复查最新完整桶、时效和轨道，仅摘要一致才写入。数据修订、新桶到达或状态变化均须重新预览审批。

### D5 产品版本与占用（G5）

| 来源 | 产品与 Play 坐标 | tag |
| --- | --- | --- |
| [上游](https://github.com/gcsagroup/aegis-browser/blob/1720631c466f318fbda1e4a3a657dab285d7e6f5/apps/browser/args/android-delivery-version.json)和 [fork](../../../apps/browser/args/android-delivery-version.json) 现行 AAB | `versionName="0.8.0"`，独立 `versionCode="1"`，范围 1–2100000000 | `android/<version>-release.<versionCode>`，候选见上文 GitHub 候选草稿 |
| [gcsagroup/aegis-browser#375](https://github.com/gcsagroup/aegis-browser/pull/375) 仍开放，[提案 ea38b0cf](https://github.com/gcsagroup/aegis-browser/blob/ea38b0cf0c49c816084619cb8ae82e6be336bb5c/apps/browser/scripts/android_version.py) | 唯一字段 `productVersion=A.B.C.N`，Play `versionName=A.B.C`。`0.8.0.1` → `0.8.0` / `2007800001` | [新格式](https://github.com/gcsagroup/aegis-browser/blob/ea38b0cf0c49c816084619cb8ae82e6be336bb5c/scripts/release/android-delivery-receipt.py) `android/vA.B.C.N-<channel>`，公开仅 `-release`，候选前加 `candidate/` |

提案公式为 `2007000000 + A × 10000000 + B × 100000 + C × 1000 + N`。`0 ≤ A ≤ 8`，`0 ≤ B,C ≤ 99`，`1 ≤ N ≤ 999`。Android 单独计数，同一 `A.B.C` 内递增 `N`，新的 `A.B.C` 从 1 开始。两套方案都由版本 PR 显式分配，Bot 和定时任务只读，禁止自动递增。提案合入前沿用现行字段，切换时重新评审首轮坐标。历史 tag 和回执按原格式校验，包括旧四段版本的末段与版本码模 10000 一致。

[Chromium pin](../../../apps/browser/ci-pins/android.json) 为 `158.0.8127.107`，fork 的[独立候选](../../../apps/browser/scripts/check-android-candidate-version.py)另核对内核 tag 和提交。AAB 会覆盖侧载 GN 模板值（[上游](https://github.com/gcsagroup/aegis-browser/blob/1720631c466f318fbda1e4a3a657dab285d7e6f5/apps/browser/args/aegis-android.gn#L57-L58) `2007000451`、[fork](../../../apps/browser/args/aegis-android.gn#L60-L61) `2007000402`）。这些值不代表 Play 占用。

- **已有登记。** [登记库](../../../scripts/release/android_product_delivery.py#L15-L99)按 `com.gcsa.aegis`、`ANDROID`、整数版本码生成唯一键。Alpha、Beta、Release 共用同一序列，禁止同码换包、换产品或重传。预检覆盖 `package`、`vm-handoff`、`upload-start`、`upload-result` 四类记录。新记录只在 `refs/tags/android-delivery-records/` 下创建并读回，兼查 `refs/heads/android-delivery-v2/`，更早的 `refs/heads/android-delivery/` 必须为空。预检不占号，包登记或 VM 交接才占号。固定源码路径额外要求高于所有已登记包与交接码。
- **拟扩展。** 打包前比较源码、登记库、Play 历史占用、各轨在发和待处理版本。所有新包须超过已知最大码。上传前重查，登记仅允许匹配本包。单码 `NOT_FOUND` 不足以证明可用。每日只读 `reconcile` 记录来源、时间、最高码和差异，无法确认则阻断。查轨若需创建 edit，须单独授权，纯只读作业只消费已授权取得的快照。冲突经新版本 PR 处理，原记录保留。

### D6 运维与故障恢复（G6）

**版本化证据。** 拟以独立回执 `android-cd-evidence-v1` 关联输入、设备、轨道和观测证据，保留原包、公开清单和 v1/v2 回执格式。由独立验证作业核对产出该证据的运行和原件，按阶段绑定仓库、应用、产品、版本、SHA/tree、run/attempt/job、制品 ID/摘要、前序回执摘要和策略版本。回执只追加。变更结构须升级 schema，未知版本或缺证据即停止。

- **写前。** 按应用串行改轨。持租约复核授权、开关、当前源码、成功上传、设备证据及远端状态。以包摘要、轨道、前序回执、原状态和目标状态（含比例）为键，关联批准的计划摘要，原子登记意图。已有结果或已达目标时只核验，发现漂移立即对账。未决意图阻止重复和冲突写入。
- **写后。** 记录 edit、运行 URL、请求摘要和回读结果。派发、上传、commit、tag 或资产写入超时，或只有 `upload-start` 时，冻结该操作，按原运行和远端身份查证。结果相符则追加对账证据，缺成功 `store` 仍不得晋升。不能证明未写入时禁止重试、删记录或换码绕过。确认未写入后仍须重新审批，仅允许按未占用的操作键重新发起。原记录全部保留，已有 `upload-start` 的码禁止重传。
- **清理。** fork [失败编译恢复](../../../scripts/release/android-delivery.py#L766-L805)只处理首次运行和编译均失败、取消或超时，且能证明签包、交接和登记未启动的情形。持独占锁核对原站点、卷、保留记录和输出归属。恢复只释放预留，保留输出和交接目录。已登记包仅按原生产者退役，私有根目录或挂载丢失时停止清理。退役不释放版本码。

**暂停和修复。** 当前客户端不能写 `halted`。拟先在 Full 增加 Halt / Resume，再独立评审 Bot 派发。管理员经对应轨道 Environment 核对精确 `inProgress` 版本、范围和原比例后申请 `halted`，读回才算暂停成功。

自动暂停默认关闭。先验证轨道支持、权限和独立 `aegis-android-halt` 的审批策略。仅在策略获批后允许受保护分支的 `halt` 作业执行这一转换，`vitals` 保持只读。未获批准或写入失败时仅冻结本地推进并告警，继续核查远端。

恢复需新审批，核对 `halted` 回执后转回原比例的 `inProgress`，读回并重新计时。暂停不会撤回已安装版本。需要修复时在 `main` 回退或修正代码，以更高版本码重新验包、验机、审批和分发。

**通知。** 在后端、候选、观测和对账运行结束时汇总异常，独立 `notify` 仅用 `issues: write`，按 `android-delivery/<key>/<stage>` 去重，创建或更新带 `android-delivery` 标签的工单。`key` 用版本码，分配前用源码 SHA 前 12 位。失败、取消后未决、未知占用、超过 96 小时未登记和清理告警均保留运行链接、阶段和下一步。

**密钥轮换。** 每年复核上传密钥，疑似泄露立即关闭交付及自动化、冻结在途写入。隔离 VM 生成新密钥并导出证书，申请 Play 上传密钥重置，生效后更新 keystore 和 `AEGIS_ANDROID_CERT_SHA256`，验签演练通过后撤出旧密钥。通知和 `docs/releases/` 轮换记录不得含秘密。

### D7 指南与 CI 路由（G7）

本 PR 同步两版指南的入口、站点状态、候选 tag、上传恢复和 Play 语义，修正中文 ruleset 笔误。[quinn521/aegis-browser#532](https://github.com/quinn521/aegis-browser/pull/532) 仍开放，单独处理 [Simple](../../../.github/workflows/android-delivery.yml#L1-L8) 三条 `codex/*` 分支的 `push` 和 `contracts`。两个基线都保留该配置，仅上游对应分支 push 执行 `ci:test`，不会交付。清理时须同步更新[旧触发器断言](../../../scripts/ci/tests/android-release.test.mjs#L39-L54)，保留手动入口和上游限制。

[目标分支路由](../../../scripts/ci/platform-impact.mjs#L254-L293)将两份指南、`.github/workflows/android-*`、`scripts/ci/tests/android-*` 选入 Android，新 SDD 未在轻量文档清单内，[回退到 macOS](../../../scripts/ci/platform-impact.mjs#L331-L346)。本 PR 在非 Draft 状态下预计走[完整质量检查](../../../.github/workflows/quality.yml)和 [Platform CI](../../../.github/workflows/platform-gate.yml#L89-L147) 的 Android、macOS 作业。[完整质量脚本](../../../scripts/ci/run-quality.mjs#L273-L275)含 `ci:test` 和 [Python 测试入口](../../../scripts/ci/run-android-release-tests.py)，Android 作业另跑 `test_android*.py`、`android-*.test.mjs`，fork 还检查分账号和锁定输出。实际结果以合并候选的路由和作业为准。

## 实施与验收

实现按阶段从 fork 晋升上游。新增开关仅在值为 `true` 时生效，默认全关。`AEGIS_ANDROID_CD_ENABLED` 控制候选，依赖 `AEGIS_ANDROID_DEVICE_GATE_ENABLED`。自动内测分发、分档放量和自动暂停须分别启用，后两项依赖 `AEGIS_ANDROID_VITALS_GATE_ENABLED`。停用时停止新操作，在途任务每次写前复查，保留占用、回执和远端现状。恢复手动流程须先对账，沿用原审批及已生效的证据要求。

| 阶段 | 交付与退出条件 |
| --- | --- |
| P0 文档与合同 | 本 PR 只完成 D7 文档。遗留触发清理由独立 PR 验证旧入口消失、手动合同和目标分支回归通过。 |
| P1 构建与版本 | D2、D5 经 fork 晋升后验证站点切换。同 SHA、同配置两次隔离试编的依赖、工具和源码摘要须一致，含 inode 的完整回执分别验真。覆盖 provider、client、锁与交接失败，版本边界、跨产品冲突和历史兼容。如采纳四段提案，另验 `N` 递增、重置和 Play 三段名。 |
| P2 设备 | 开发期先完成 S1。验证同次和分次导入、伪造与缺失回执、设备离线阻断，保留一次真实 Alpha 的 D3 回执与内测安装结果。若恢复 CD 时已用首轮码，另经版本 PR 分配新码。 |
| P3 自动候选 | D1、D6 连续 7 天无需人工补跑，逐日记录选择或跳过原因，至少一个实际候选成功。覆盖权限变化、人工竞争、失联、重复意图与主线前移，验证无重复写入、通知去重和每日对账。 |
| P4 更新放量 | D4、D6 先用无凭据夹具覆盖跨轨保留、缺数、夏令时、超阈值、审批漂移和暂停恢复。获批后在符合条件的测试更新演练 Beta 分档、暂停和恢复。生产更新另批，至少完成 1% 档观察、读回与推进评审。 |

现有无凭据用例覆盖[产品和比例矩阵](../../../scripts/release/test_android_release_matrix.py#L169-L215)、[跨轨快照](../../../scripts/release/test_android_play.py#L242)、[登记响应丢失](../../../scripts/release/test_android_release_matrix.py#L2265)和[候选 tag 漂移](../../../scripts/release/test_android_release_matrix.py#L3671)。各实现 PR 按改动扩展[交付矩阵](../../../scripts/release/test_android_release_matrix.py)、[Play 夹具](../../../scripts/release/test_android_play.py)和 [Node 合同](../../../scripts/ci/tests/android-release.test.mjs)。托管检查、站点部署、真机和商店验收分别记录。

## 待评审

1. 合并时管理员身份取证、独立批准者要求及自动准入是否可接受？内测分发如何单独授权？
2. 是否采用 D4 的比例、观察期、3 倍上限、500 / 100 人样本、7 日基线、1.2 倍或 0.1 个百分点容差与小时 2 倍预警？重点机型和无基线候选如何评审？
3. 各轨暂停能力与凭据边界如何验证？是否允许独立暂停作业免逐次人工确认？
4. 首期设备数量、机型与升级留样如何安排？
5. 首次打包前由谁确认 Play 占用及升级下限？版本提案若先落地，如何调整首轮坐标并保留查询证据？
