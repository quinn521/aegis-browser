# Aegis Android 持续交付 SDD · 首版

**状态：设计提案，待评审。** 基线 fork `develop@9dff5813`。本文只定义目标与分阶段改动，不修改工作流、不创建 Environment 或变量、不上传任何包。Play 上传、候选 Draft 与公开 Release 仍只在上游 `gcsagroup/aegis-browser` 的受保护 `main` 执行；实现经 fork PR 晋升。现有门禁见 [Android GitHub 公开发布](../../development/android-github-public-releases.zh-CN.md) 与 [Android 构建指南](../../../apps/browser/docs/android.zh-CN.md)。

## 现状

| 入口 | 作用 | 触发 |
| --- | --- | --- |
| `android-delivery.yml`（Simple） | 仅打包、打包并上传 `internal` draft、Status / Wait / Release Wait | 管理员手动；另有指向 3 个旧 `codex/*` 分支的 `push` 合同作业 |
| `android-delivery-full.yml`（Full） | 按回执续跑 Upload、Status、distribute、submit | 管理员手动 |
| `android-delivery-bot.yml`（Bot） | 管理员门禁后由 App 派发上述操作及 GitHub 公开发布 | 管理员手动 |
| `android-delivery-backend.yml` | admission → compile → vm-handoff 或 package → record → retire → store / draft / query | 仅被调用 |
| `android-github-release.yml` | 公开 prerelease 与 stable 晋升 | 仅 Bot 派发 |

交付安全模型已经完整：96 小时准入、撤销清单、versionCode 一次性占用、两种签名路线、plan digest 审批、tag ruleset 与分级 Environment。缺的是「持续」：没有自动候选、没有真机关、没有分阶段放量策略和运维闭环。

## 问题

| 编号 | 缺口 | 本文设计 |
| --- | --- | --- |
| G1 | `main` 合并后不会自动产出候选；`push` 触发是遗留配置 | D1 |
| G2 | #444 前仍用单账号构建机，正式 provider 与 `build-inputs` 回执未接入产出 | D2 |
| G3 | 无真机测试关；#210 S1 验收未完成 | D3 |
| G4 | internal → beta → production 无放量比例、观察期、暂停与回滚条件，无 vitals 门禁 | D4 |
| G5 | versionCode 手填，未与 Play 占用自动对账 | D5 |
| G6 | 无暂停 / 恢复操作、上传密钥轮换、失败通知与状态总表 | D6 |
| G7 | 公开发布文档笔误与入口说法不一致 | D7（随本文修正） |

## 边界

- 自动化只覆盖 **Alpha → Play `internal`**。Beta、Release、production 放量和 GitHub 公开发布始终需要管理员审批。
- 自动化可以执行「更安全」方向的写入（暂停放量、停发候选），不能自动扩大受众。
- 不改变既有签名路线、回执格式与审批绑定；新增证据以新字段并入 plan digest。
- 每个新能力有独立开关变量，取值恰好为 `true` 才生效；关闭即回到当前手动流程。

## 设计

### D1 自动候选（G1）

新增 `android-cd.yml`，开关 `AEGIS_ANDROID_CD_ENABLED`。

- **触发**：每日 `schedule`（UTC 18:00，即北京时间 02:00）加管理员 `workflow_dispatch`。不按每次合并触发：单次编译上限 4320 分钟，逐提交排队只会堆积。
- **选取**：取受保护 `main` 当前 tip。tip 已有候选记录、在撤销清单内，或同 SHA 的 `Platform Gate`、`Quality`、`Secret Scanning` 任一不是 `success`，则本轮跳过并记录原因。
- **并发**：沿用 backend 的 `aegis-release-<repo>` 队列；若已有交付运行，本轮直接跳过，不排队。
- **自动准入**：新增准入类型 `automatic`。人工准入要求「当前操作者是管理员」，自动准入改为要求「该 SHA 经已合并 PR 进入 `main`，合并者与至少一名批准者在合并时与准入时均为仓库管理员」。准入记录绑定 PR 号、合并者、批准者与检查运行 ID，其余规则（源码树、96 小时、撤销复核）不变。
- **范围**：固定 `product=Alpha`、`signing_route=actions`、操作 Package and upload。D3 真机关通过且 Play 报告 `VALID` 后，把该版本在 `internal` 轨道置为 `completed`，只覆盖内部测试人员。
- **清理遗留触发**：删除 `android-delivery.yml` 的 `push` 分支与 `contracts` 作业。PR 已由 `platform-gate.yml` 运行 `run-android-release-tests.py` 与 `scripts/ci/tests/android-*.test.mjs`。删除前核对 `ci:test` 中非 Android 的合同在 `Quality` 或 `Platform Gate` 中仍有覆盖；缺失的迁入 `Platform Gate`。

### D2 正式构建输入切换（G2）

以 #444 为前置，D1 在切换完成前不得开启。

- 删除 `android_build_uses_private_inputs` 的单账号过渡准入，APK、candidate 与 AAB 三条产出路径同时切到 provider（`ANDROID_PRIVATE_INPUTS_API = 2`）。
- 每次正式构建都要求封存的 `build-inputs` 回执；回执摘要写入包记录和 plan digest。只有 `tool-inventory` 回执不足以构建。
- 顺序固定为：provider 与同步准入 → 分配 versionCode（D5）→ 创建 spool → 编译。provider 失败时不消耗版本号。
- 验收：同一 SHA 连续两次构建的 `build-inputs` 摘要一致；人为破坏 provider、client 或准入时，各自在分配版本号前失败。

### D3 真机门禁（G3）

新增 `device-gate` 作业，位于 `record` 之后、`store` 之前；开关 `AEGIS_ANDROID_DEVICE_GATE_ENABLED`。专用设备 runner 标签为 `aegis-android-device-<runner-name>`，只连接测试机，不持有签名或 Play 凭据。

1. **契约与 instrumentation**：完成 #210 S1。同一编译运行额外产出 `AegisAccessOptionsTest.apk` 和 `ChromiumNetTestSupport.apk`，摘要并入包记录。设备 runner 安装后运行 instrumentation，结果以 JUnit XML 保存。
2. **发行包冒烟**：签名 VM 用上传密钥从已封存 AAB 生成 universal APK（`bundletool build-apks --mode=universal`），摘要写入回执。设备 runner 卸载测试包后安装该 APK，执行启动、首页加载、设置页、Agent 入口和 Access 开关的冒烟用例。上传密钥签的 APK 与 Play 分发签名不同，但字节来源相同。
3. **证据**：设备型号、Android 版本、安全补丁级别、ABI、APK 摘要、逐用例结果，封存为 `device-gate` 回执。`store`、`distribute` 和自动 `internal completed` 都要求该回执与包摘要一致。
4. **抖动**：每个用例最多自动重试一次，两次结果都记录。隔离清单 `scripts/ci/android-device-quarantine.json` 中每项须带 issue 链接与到期日；过期条目视为失败。

首版一台 arm64 真机即可。设备离线时 `device-gate` 失败，不跳过。

### D4 轨道晋升策略（G4）

| 产品 | 路径 | 放量 | 最短观察期 | 推进 |
| --- | --- | --- | --- | --- |
| Alpha | `internal` | `completed` | — | D1 自动 |
| Beta | `internal` → `beta` | 20% → 50% → `completed` | 每档 24 小时 | 管理员审批 |
| Release | `internal` → `production` | 1% → 5% → 20% → 50% → `completed` | 24 / 24 / 48 / 48 小时 | 管理员审批，`aegis-android-submit` |

- **代码改动**：`android-play.py` 的 `update_track` 现在禁止 production 使用 `inProgress`，production 只能 `submit` 为 `completed`。需要放开 production 的 `inProgress` + `userFraction`，并仅限 `aegis-android-submit` Environment 使用。
- **vitals 门禁**：新增只读作业 `vitals`，通过 Play Developer Reporting API 按 versionCode 读取 `userPerceivedCrashRate`、`userPerceivedAnrRate` 与 `distinctUsers`。凭据独立放在 Environment `aegis-android-vitals`，只授予查看应用信息与报表的权限，不复用上传用的 `AEGIS_PLAY_JSON_KEY_DATA`。
- **推进条件**（阈值待评审）：观察期已满；该档 `distinctUsers` 不低于 500，不足时延长观察期；崩溃率与 ANR 率低于 Play 不良行为阈值（当前公开值为 1.09% 与 0.47%，以 Play 当期文档为准），且不超过上一 stable 版本的 1.2 倍；数据日期覆盖观察期末（报表通常滞后约一天，数据不新鲜时不推进）。
- **审批绑定**：推进预览输出 vitals 快照摘要，plan digest 绑定快照、目标比例与 versionCode。批准后重算，摘要一致才写入。
- **自动暂停**：放量期间每 6 小时评估一次。超过阈值时，自动将该版本置为 `halted`（D6），并发出通知。恢复需要人工审批。

### D5 版本号自动分配（G5）

- `versionName` 仍由 PR 修改 `apps/browser/args/android-delivery-version.json`。文件中的 `versionCode` 改为下限，字段更名为 `versionCodeFloor`，读取端兼容旧字段一个版本周期。
- Bot 与自动候选的 `build` 允许取值 `auto`：`next = max(下限, android-delivery-v2 中已登记的最大值, Play 全部轨道与 bundles 中的最大值) + 1`，上限仍为 2100000000。分配即原子创建一次性占用记录，失败运行消耗的号码不再复用，留空号是预期行为。
- 准入规则相应调整：versionName 仍须与提交内一致；versionCode 改由占用记录绑定，编译时注入，签名后清单核验不变。历史四段式凭据的末四位规则只对旧凭据生效。
- **对账**：每日只读 `reconcile` 作业比较登记库与 Play：Play 有而登记库无、登记库有占用但超过 96 小时仍无回执的情况都会触发通知（D6），只报告，不自动修复。

### D6 运维闭环（G6）

- **暂停 / 恢复**：Full 与 Bot 新增 `Halt rollout`、`Resume rollout`。暂停把目标轨道上该版本的 `inProgress` 置为 `halted`，任一管理员可直接执行，也允许 D4 自动执行。恢复回到暂停前的 `userFraction`，需要 Environment 审批。
- **回滚**：已安装用户无法降级 versionCode。回滚的做法是：先暂停，在 `main` 上 revert，再以更高 versionCode 走同一流程；可缩短观察期，但不跳过 D3。本方案不依赖 Play Console 的手动回退能力。
- **上传密钥轮换**：每年复核一次，泄露时立即执行。泄露时先把 `AEGIS_ANDROID_RELEASE_ENABLED` 设为非 `true`。在签名 VM 内生成新密钥，导出证书，经 Play Console 申请重置上传密钥。生效后更新 keystore 与 `AEGIS_ANDROID_CERT_SHA256`，用测试密钥演练签名与验签，再撤销旧密钥文件。轮换记录写入 `docs/releases/`，不含秘密。
- **失败通知**：backend、`android-cd.yml`、`vitals` 与 `reconcile` 末尾加 `notify` 作业（`if: failure()` 或检测到异常）。作业只申请 `issues: write`，按 `android-delivery/<versionCode>/<stage>` 去重，创建或更新带 `android-delivery` 标签的 issue，写明运行 URL、阶段与下一步。不写入秘密和签名材料。

### D7 文档修正（G7）

随本文修正公开发布文档：修正「创建创建保持开放」笔误；首段说明公开发布由 Bot 控制器发起，打包、上传和状态查询可经 Bot 派发，也可由管理员直接在 Simple / Full 运行。中英两版同步修改。

## 状态与职责总表

| 状态 | 进入条件 | 证据 | 执行者 | Environment |
| --- | --- | --- | --- | --- |
| admitted | 人工或 `automatic` 准入 | 准入记录 | 管理员 / Bot App | `aegis-android-bot` |
| compiled | provider 与 `build-inputs` 通过 | 未签名 AAB、测试 APK 摘要 | 编译 runner | — |
| signed / recorded | 签名、验签、回执读回 | 封存包、回执、universal APK 摘要 | 签名 VM | `aegis-release-android` |
| device-verified | instrumentation 与冒烟通过 | `device-gate` 回执 | 设备 runner | — |
| uploaded | Play draft 写入 | draft intent / result | Play 作业 | `aegis-play` |
| valid | Play `generatedApks` 为 `VALID` | Release Wait | Play 作业 | `aegis-play` |
| internal | `internal` `completed` | 轨道回读 | 自动或管理员 | `aegis-android-distribute` |
| staged x% | vitals 通过且审批 | vitals 快照、plan digest | 管理员 | `aegis-android-distribute` / `aegis-android-submit` |
| halted | 阈值超标或人工暂停 | 轨道回读、通知 issue | 自动或管理员 | 同上 |
| completed | 最后一档审批 | 轨道回读 | 管理员 | `aegis-android-submit` |
| prerelease / stable | 既有公开发布流程 | tag、Release、资产摘要 | 管理员 | `aegis-android-github-production` |

## 分阶段计划

| 阶段 | 内容 | 退出条件 |
| --- | --- | --- |
| P0 | D7 文档修正；删除遗留 `push` 触发与 `contracts`（D1 末项） | 合同测试仍由 PR 门禁覆盖 |
| P1 | D2 #444 切换；D5 自动分配与对账 | 两次同 SHA 构建 `build-inputs` 一致；`auto` 号段在演练中连续且不复用 |
| P2 | D3 真机门禁，完成 #210 S1 | 一次真实 Alpha 候选附带完整 `device-gate` 回执 |
| P3 | D1 夜间自动 Alpha；D6 通知与 `reconcile` | 连续 7 天自动候选无人工干预，失败均生成去重 issue |
| P4 | D4 放量与 vitals；D6 暂停 / 恢复 | 演练一次 Beta 放量并人工暂停、恢复；Release 至少完成 1% 档并按门禁推进 |

各阶段经 fork PR 晋升上游，PR 上保持无凭据合同与 Android 矩阵绿色。

## 验收

- 无凭据合同：自动准入的合并者与批准者校验、跳过原因、versionCode 计算与冲突、vitals 判定（样本不足、数据过期、超阈值）、暂停与恢复请求体、通知去重键，均用 `scripts/release/test_android_*.py` 夹具覆盖。
- Play 写入：在已有测试应用或新测试号上演练 `halted`、`inProgress` 与 production 放开后的请求，以读回结果为准。
- 真机：保留 P2 的设备与逐用例证据。

## 取舍

- **夜间触发，而非按合并触发**：编译时长远超合并间隔，按合并触发只会排队；夜间运行取最新绿色 tip 已满足每日候选。
- **以 PR 合并者作为自动准入依据**：不新增人工步骤，责任仍落到管理员。代价是 `main` 的合并权限成为安全边界，需与分支保护一起评审。
- **允许自动暂停**：暂停只缩小受众，风险低于继续放量；恢复仍需审批。
- **冒烟使用上传密钥签名的 APK**：可在上传前发现问题，代价是签名与用户实际安装的包不同。Play 分发后的复测留作后续。

## 迁移与回滚

新能力分别由 `AEGIS_ANDROID_CD_ENABLED`、`AEGIS_ANDROID_DEVICE_GATE_ENABLED`、`AEGIS_ANDROID_VITALS_GATE_ENABLED` 开关控制。关闭任一开关，即回到对应的手动流程，已登记的记录与回执保持有效。`versionCodeFloor` 兼容旧字段，回滚 D5 时把当前最大已用号码加一写回 `versionCode`。

## 待评审

1. 自动准入以「PR 合并者与批准者为管理员」为依据是否可接受。
2. D4 的比例、观察期、500 用户样本与 1.2 倍相对阈值。
3. 自动暂停是否需要额外的人工确认。
4. 首版设备数量与机型。

## 当前变更范围

本文与 D7 文档修正。D1–D6 的代码按 P0–P4 分别提交 PR。
