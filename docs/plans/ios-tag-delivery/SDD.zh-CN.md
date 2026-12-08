# iOS Tag 触发交付 SDD

- 状态：草案 v0.4。第 11 节开放问题已于 2026-12-08 全部按推荐拍板；v0.3 新增 §8.1 cloud 签名路径的恢复（开放问题 9）；v0.4 新增 §7.1 维护线（开放问题 10），迁移目标改为 `1.1.0`，§8.1 C2 改为“准入线未前进”窗口（开放问题 11）
- 日期：2026-12-08
- 基线：`feat/ios-cd-docs` `2ee91877`（draft PR #531）
- 模型说明：按 AGENTS.md，设计应由 `gpt-6.2-astra` / `high` 完成。该模型额度到 "Dec 12th, 2026 8:29 PM"（未注明时区）前不可用，用户指定改用当前会话模型完成设计与 review。

## 1. 目标与非目标

目标：仓库 Admin 推送一个 tag 后，按 tag 中的通道（alpha / beta / release）和四段版本号，自动完成打包、签名、上传 TestFlight、等待 Apple 处理，以及该通道的默认分发，中间不需要再手动 dispatch。

非目标：

- 自动提交 App Store 审核或自动公开上架。
- 自动创建 GitHub 公开 Release（仍走 `ios-github-release.yml` 和 Bot controller）。
- 修改 `docs/plans/ios-delivery-recovery-sdd/SDD.zh-CN.md` 的恢复语义；本设计只接入它。
- macOS 和 Android 交付。

## 2. 已核实的现状

| 项 | 现状 | 位置 |
| --- | --- | --- |
| tag 触发 | `push.tags: candidate/ios/*` 只做 `package`，`destination=github-draft`，不上传 | `.github/workflows/ios-delivery.yml:92-94`，`scripts/release/ios-delivery-plan.py:170-182` |
| tag 语法 | `candidate/ios/<1-3 段版本>-<alpha\|beta\|release>.<build>`，push 时不接受任何手工参数 | `ios-delivery-plan.py:173` |
| 签名方式 | 默认 `cloud` + `development` 归档；注解 tag 可用 `aegis-ios-signing-v1` 指定 `manual` / `cloud`，且 `sourceSha` 必须等于 tag 指向的提交 | `ios-delivery-plan.py:269-292` |
| 推送者授权 | push 事件只在 `ios-delivery.yml` 且 ref 以 `refs/tags/candidate/ios/` 开头时放行，actor 和 triggering actor 都要实时 Admin | `scripts/ci/ios-operator.mjs:246-272` |
| dispatch ref | dispatch 必须来自 `refs/heads/`，且该 ref 列在准入线清单中，源码还必须等于该线 tip。tag ref 无法 dispatch，三层都会拒绝；规则集 26197476 只管 tag 的创建、更新和删除，不是阻断点 | `ios-operator.mjs:246-249`，`scripts/release/ios-delivery-plan.py:39`，`scripts/ci/ios-release-preflight.mjs` |
| 准入线清单 | `scripts/ci/ios-release-lines.json` 只有 `refs/heads/main` 和 `refs/heads/releases/ios/1.0`；它必须和 `.github/workflows/quality.yml:13` 一致，由 contracts check 校验 | `scripts/check-repo-contracts.mjs` |
| 源码门禁 | tag 提交必须恰好等于一条准入发布线（`main`、`releases/ios/1.0`）的 tip，且同 SHA 质量检查已通过 | `scripts/ci/ios-release-preflight.mjs`，`scripts/ci/ios-release-lines.json` |
| tag 规则集 | `iOS candidate tags require repository Admin`（26197476）：`refs/tags/candidate/ios/**/*` 的 creation/update/deletion 只有 Admin 角色可 bypass（`bypass_mode: always`） | GitHub ruleset |
| 公开 tag | `ios/<version>-<beta\|release>.<build>` 由 GitHub Release 工作流生成，规则集 27531534 使其不可变 | `scripts/release/ios-github-release.py:346` |
| 版本来源 | fastlane 用 xcargs 传入 `MARKETING_VERSION` / `CURRENT_PROJECT_VERSION`，`apps/ios/project.yml` 只是默认值；云端归档时 `cloud-archive.py:152` 把 dispatch 输入的版本传给构建 | `fastlane/lib/release.rb:117-118,398` |
| 版本历史 | main 的 `project.yml` 是 `"1.2"` / `172`，由 `cec067b8`（2026-12-06）从 1.1 / 166 改来。1.1.0(47) 于 2026-12-06 在 main `8a28e6eb` 上打包上传，正在 TestFlight 内测，尚未送审，是下一个送审版本。run 历史中 1.1.0 的最大 build 是 200。`releases/ios/1.0` 是 `"1.0"` / `127`，tip `df7da157`，发过 1.0.2(18) 和 1.0.3(20) | upstream，Actions run 历史 |
| 占用键 | `sha256([application, 'IOS', 补零到三段的 version, build])` | `scripts/release/product_delivery.py:15-22` |
| 重跑 | `package-upload` 与 `recover-delivery` 只允许 attempt 1 | `ios-delivery-plan.py:306` |
| 可恢复 | 只有 `package-upload` + `manual` + `refs/heads/main` 的 dispatch 标记为可恢复 | `ios-delivery-plan.py:159-163` |
| 原机绑定 | 可恢复的运行在 runner 标签里追加原签名 runner 名对应的标签，恢复时使用记录里的原 runner；实际 runner 与主机身份由原机校验复核 | `ios-delivery-plan.py` `signing_runner()`，`scripts/release/ios_manual_delivery.py` |
| 签名 runner 启动器 | 直接报错："Signing runner launcher is disabled until fail-closed pre-execution isolation is implemented" | `scripts/release/ios-runner.py:152` |
| 已有 tag | `ios/1.0.0-release.38`、`ios/1.0.2-release.18`、`ios/1.0.3-release.20`、`candidate/ios/1.0.1-release.20` | upstream |

结论：现在只有“tag → 私有 Draft”是自动的，上传 TestFlight 需要 Admin 手动 dispatch Simple、Full 或 Bot。

## 3. 版本与 tag 语法

### 3.1 Apple 约束

- `CFBundleShortVersionString`：必须是三段整数，例如 `10.14.1`。
- `CFBundleVersion`：一到三段整数；写更多段时系统会忽略多出的部分。

因此四段号不能直接写进任一字段。

### 3.2 四段号映射

四段号 `A.B.C.N`：

- `MARKETING_VERSION = A.B.C`（总是三段，不再使用 `1.1` 这种两段写法）
- `CURRENT_PROJECT_VERSION = N`（单个整数，全局递增，含义同 macOS stable 的第四段）

占用键不变：`allocation(app, A.B.C, N)`。

iOS 与 macOS 的完整映射对照见 [Apple 平台四段版本号映射](../../development/apple-four-part-versioning.zh-CN.md)。

### 3.3 tag 格式

```text
candidate/ios/vA.B.C.N-alpha
candidate/ios/vA.B.C.N-beta
candidate/ios/vA.B.C.N-release
```

解析正则（不允许前导零，保证一个占用键只对应一个 tag 字符串）：

```text
^refs/tags/candidate/ios/v(0|[1-9][0-9]{0,9})\.(0|[1-9][0-9]{0,9})\.(0|[1-9][0-9]{0,9})\.([1-9][0-9]{0,9})-(alpha|beta|release)$
```

选择 `candidate/ios/` 命名空间的理由：

- 现有 `push.tags: candidate/ios/*` 已经匹配（tag 中没有额外的 `/`），不用新增触发器。
- Admin-only 规则集 26197476 和 operator 的 push 放行条件已覆盖这个前缀，不扩大特权面。
- `ios/` 是 GitHub Release 生成的公开不可变 tag，人工 tag 不能和它混用。

示例（假设 ASC 最大 build 不超过 200）：`candidate/ios/v1.1.0.201-alpha`、`candidate/ios/v1.1.0.202-beta`、`candidate/ios/v1.1.0.203-release`。

### 3.4 真源

- 版本和 build 以 tag 为准，fastlane 继续用 xcargs 覆盖。
- `apps/ios/project.yml` 的 `MARKETING_VERSION` 补零后必须等于 `A.B.C`，否则拒绝。这样在仓库里升 marketing 版本仍要走 PR，tag 不能凭空造版本。
- `CURRENT_PROJECT_VERSION` 不做校验，只作本地构建默认值；否则每次发版都要先提交一次 build 号。

### 3.5 N 全局递增

- 新增记录类型 `build-high-water`，按 application 保存已占用的最大 N，用现有 Records 存储做 compare-and-swap 更新。
- 准入时要求 `N > max(high-water, 所有历史 iOS tag 的 build, App Store Connect 上该 App 的最大 build)`。三者取最大值是为了兼容迁移前的旧数据。
- 迁移后的第一个 N 必须大于 200（run 历史中 1.1.0 的最大 build）、172（project.yml 当前值）和 ASC 上该 App 的最大 build。写初始 high-water 前，先用只读 Status 核实 ASC 最大值。
- 所有门禁通过后才写入占用（claim），被拒绝的 tag 不消耗 N。
- 查询 ASC 最大 build 需要 ASC API key。现有 admission 跑在 `ubuntu-24.04` 且没有 Environment secret，所以这一步要放进一个使用 `aegis-ios-store` 的独立 job，在写占用之前执行。
- Records 是否支持 compare-and-swap 尚未核实。如果不支持，就依靠 `ios-delivery-<repo>` 串行并发组保证同一时刻只有一个写入者，并在写入后回读校验。

### 3.6 拒绝规则

| 情况 | 处理 |
| --- | --- |
| 不符合 3.3 正则，或有前导零 | 拒绝，不占用 |
| 开关变量里未启用该通道 | 拒绝，不占用 |
| `A.B.C` 和 project.yml 不一致 | 拒绝，不占用 |
| `N` ≤ 全局最大值 | 拒绝（回退或重复） |
| 同一占用键已有记录（例如删 tag 后重推） | 拒绝；按第 8 节恢复或换新 N |
| release 通道的 `A.B.C` 低于已公开 release 的最高版本 | 拒绝 |
| tag 指向的提交不满足第 5 节源码门禁 | 拒绝，不占用 |
| 同一提交打多个通道 tag | 允许，但每个 tag 要有自己的 N |
| 维护线 `releases/ios/A.B` 上的 tag，版本不是 `A.B.x` | 拒绝，不占用（§7.1） |
| main 上的 tag，`A.B` 等于任一现存维护线 | 拒绝，不占用（§7.1） |
| 维护线上的 alpha tag | 拒绝，不占用；alpha 只在 main 上打 |
| tag 提交所在的线已退出准入线清单 | 拒绝，不占用 |

同一 IPA 不能跨通道晋级：打包时已经把 `AEGIS_FIREBASE_CHANNEL` / `AEGIS_ACCESS_RELEASE_CHANNEL` 写进产物（`release.rb:399`），所以 beta 和 release 都必须单独打包。

## 4. 各通道做到哪一步

| 通道 | profile | 自动完成 | 仍需人工 | 原因 |
| --- | --- | --- | --- | --- |
| alpha | alpha | 打包 → 签名 → 上传（`testFlightInternalTestingOnly=true`）→ Wait → 分发到 `vars.AEGIS_IOS_TAG_ALPHA_GROUPS` 内部组 | 无 | 内部测试不需要 Apple Beta 审核 |
| beta | beta | 打包 → 签名 → 上传 → Wait → 分发到内部组 | 外部组分发需要 Environment `aegis-ios-tag-beta-external` 审批；审批后自动提交 Beta App Review | 外部测试需要 Apple 审核，且现有模型要求单独授权 |
| release | release | 打包 → 签名 → 上传 → Wait → 分发到内部组，输出交付回执 | 提交 App Store 审核、公开上架、GitHub Release | 生产发布必须单独授权；v1 不自动提审 |

说明：

- beta 通道 v1 只做 `standard` 类型。带密封外部节点的 `external-beta`（手动签名、私有输入）继续走手动 dispatch，见开放问题 4。
- private Alpha（`yes` / `presets`）依赖专用 runner 和私有输入，不接入 tag 触发。

## 5. 门禁顺序

admission 按顺序执行，任何一步失败都不写占用：

1. **推送权限**：规则集 26197476 保证只有 Admin 能创建 tag。
2. **operator**：`ios-operator.mjs --context delivery` 校验 push actor 为实时 Admin（现有逻辑）。
3. **开关**：`AEGIS_IOS_RELEASE_ENABLED=true`，且新变量 `AEGIS_IOS_TAG_DELIVERY_CHANNELS`（逗号列表，如 `alpha` 或 `alpha,beta,release`）包含该通道。未设置时新语法一律拒绝，可分阶段启用。
4. **tag 对象**：读取 `git/ref/tags/<tag>`；轻量 tag 必须直接指向 `GITHUB_SHA`；注解 tag 沿用 `aegis-ios-signing-v1` 规则。
5. **源码**：提交必须恰好等于一条准入发布线 tip（现有规则），且版本与该线匹配（§7.1）。
6. **等待同 SHA 质量**：参照 macOS stable，轮询同 SHA 的 CI 和 Secret Scanning，最多 60 分钟；超时即失败。现有 preflight 只检查一次，需要加等待。
7. **GeoSite**：`ios-verify-delivery-geosite.sh`（现有）。
8. **版本与 N**：第 3.4–3.6 节全部校验通过后，原子写入占用和 high-water。
9. **Environment**：上传 job 使用 `aegis-ios-store`；beta 外部分发和 release 后续步骤各自使用带 reviewers 的 Environment。
10. **并发与重跑**：沿用 `ios-delivery-<repo>` 串行组，`cancel-in-progress: false`，多个 tag 排队执行；`package-upload` 只允许 attempt 1。

## 6. 签名与上传

- **默认签名**：无注解的 tag 走 `cloud`：在自托管 Mac 上用 `development` 身份归档，再用 Distribution 导出（现有链路）。注解可以指定 `manual`。
- **runner 可用性**：签名 runner 的启动器默认关闭，Mac 离线时 job 会一直排队。v1 给归档 job 设超时（建议 120 分钟），超时按第 8 节处理；运维文档写明“推 tag 前确认签名 Mac 在线”。是否改用托管 runner 见开放问题 5。
- **上传**：沿用现有 altool 上传，以及恢复 SDD 中的 SHA-256 / MD5 对账。
- **可恢复范围**：现在只有 `refs/heads/main` 的 dispatch 可恢复。改为同时接受 push 事件，条件是源码属于 `main` 线，并沿用 `signing_runner()` 的原签名 Mac 标签绑定，恢复时不换机。
- **cloud 签名的恢复**：现有 `eligible` 要求 `signing_mode == 'manual'`，而 tag 默认走 `cloud`，所以 cloud 不进入手动恢复入口。cloud 包的字节在 Actions 工件里，由 Records `package` 记录按 digest 锁定，恢复不需要绑定原签名 Mac。规则见 §8.1。
- **幂等**：先写占用再导出，上传前写上传意向；同一 tag 不能重跑，只能用 `恢复交付` 带原 run ID 处理。

## 7. 与现有入口的关系

| 入口 | 处理 |
| --- | --- |
| 旧语法 `candidate/ios/<ver>-<profile>.<build>` | 迁移期保留，仍只进私有 Draft；新语法稳定后拒绝 |
| Simple / Full | 保留，作为 Status、Wait、恢复、Metadata、Compliance、Distribute 的手工工具；手动 Package and upload 也保留，但受同一 high-water 约束 |
| Bot | 保留；Package and upload 标为次选入口 |
| GitHub Release | 不变；release tag 的 Wait run 可作为它的 `status_run_id` 输入 |
| Release Validation `cloud-poc` | 不变 |

迁移步骤：

1. 把 main 上 `project.yml` 的 `MARKETING_VERSION` 从 `"1.2"` 改成三段 `"1.1.0"`（单独 PR）。1.1.0 还没送审，main 继续承载 1.1；`CURRENT_PROJECT_VERSION` 不动。
2. 实现新语法解析、high-water 记录、质量等待和通道分发，开关默认关闭。
3. 写入初始 high-water：取历史 tag、ASC 和 project.yml 中的最大 build。
4. 设置 `AEGIS_IOS_TAG_DELIVERY_CHANNELS=alpha`，打一次 alpha tag 验证。
5. 依次启用 beta、release。
6. 稳定后拒绝旧语法，并更新三语 `ios-cd` 和 `ios-release` 文档。

### 7.1 维护线

模型：main 只打 tag 是默认流程；需要修复已送审或已上线的版本时，才开长期的次版本维护线，修复先进 main 再 backport。线的数量和寿命受下面的规则限制。

- **开线时机**：某个次版本第一次送审 App Store 时，从送审 build 的源码提交切出 `releases/ios/A.B`。例如 1.1.0 送审时切 `releases/ios/1.1`，之后用单独 PR 把 main 的 `project.yml` 改为 `"1.2.0"`。
- **开线方式**：Admin 发一个 PR，同时在 `scripts/ci/ios-release-lines.json` 和 `.github/workflows/quality.yml:13` 加入新线，由 contracts check 保证两处一致。PR 合并前，新线的 tag 都会被源码门禁拒绝。
- **分支保护**：现有分支规则集看起来只覆盖 main，`releases/ios/*` 是否受保护**未核实**。实现前要为 `releases/ios/*` 配置规则集：必须走 PR、禁止 force push、禁止删除。
- **版本约束**：
  - `releases/ios/A.B` 上的 tag，版本必须是 `A.B.x`。
  - main 上的 tag，`A.B` 不能等于任何现存维护线的 `A.B`。
  - 维护线只接受 beta 和 release；alpha 只在 main 上打。
  - `project.yml` 一致性检查（§3.4）在每条线上各自生效：维护线上的 `MARKETING_VERSION` 由 backport PR 升到 `A.B.x`。
- **修复流向**：修复先合进 main，再用 `git cherry-pick -x` 通过 PR 搬到维护线，PR 描述引用 main 上的原 PR。紧急修复可以先落线，但在 main 的下一个 tag 之前，必须用 PR cherry-pick 回 main。v1 靠 review 执行这条规则，admission 不做校验。
- **不回流**：维护线不 merge 回 main。原因：线专属的版本号每次 merge 都会冲突；线是长期的，且可能同时存在多条；遗忘回流就会漏修；修复应基于最新代码编写。
- **N 全局共享**：所有线共用同一个 `build-high-water` 和并发组 `ios-delivery-<repo>`，N 跨线单调递增。
- **退线**：下一个次版本公开上线后，Admin 用 PR 把旧线从两处清单移除。分支不删除，保留作审计；已有 tag 和 Records 不变。之后该线上的 tag 一律拒绝。
- **数量**：同时存在的维护线通常不超过两条，一条对应线上版本，一条对应审核中的版本。
- **现有线**：`releases/ios/1.0` 继续服务 1.0.x，1.1.0 公开上线后退线。

## 8. 失败与恢复

| 失败位置 | 留下的状态 | 处理 |
| --- | --- | --- |
| admission 任一门禁 | 无占用 | 修正后删除并重推同一 tag，或改用新 tag |
| 质量等待超时 | 无占用 | CI 通过后删除并重推同一 tag |
| runner 离线超时 / 归档失败 / 导出或封存失败 | 有占用，无 `package` 记录 | 该 N 作废，用新 N 打 tag（§8.1 C1） |
| 导出后、上传前中断 | 有密封 IPA，无上传意向 | 工件未过期：Full → Upload，使用原回执（manual 按恢复 SDD；cloud 见 §8.1 C2） |
| 上传中断 | 有上传意向 | `恢复交付`：只读对账（manual 按恢复 SDD；cloud 见 §8.1 C3） |
| Apple 处理失败或 Wait 超时 | 已上传 | Simple / Full 的 Status、Wait |
| 分发失败 | 已处理 | Full 的 Distribute，使用回执 |

### 8.1 cloud 签名路径的恢复

本节是开放问题 9 的设计，由当前会话模型完成（替代 `gpt-6.2-astra` / `high`，未经独立 review）。它细化恢复 SDD 第 9 行已有的 cloud 规则，不改变 manual 恢复语义。

**已核实的依据**

- cloud 包的字节在 GitHub Actions 工件里，不在签名 Mac 上。`ios-package` 上传 `ios-package-<run>-<attempt>`（保留 30 天）。`seal-package` 调用 `ios-durable.py seal`，把 `artifact_id`、`artifact_digest`、`package_job_id` 永久写进 Records 的 `package` 记录。
- `ios-development-archive-*` 只保留 7 天，`ios-cloud-signing-evidence-*` 保留 14 天。v1 不从归档重新导出，所以恢复不依赖这两个工件。
- `ios-durable.py` 的 `producer()` 接受 `push` 事件，tag 触发的运行可以作为原始生产者。
- 原运行失败时，`ios-action.py` 的 `import_package()` 只凭 `package` 记录取回工件，并逐字节比对 digest；工件过期就拒绝。它还要求当前检出的 HEAD 等于原 `sourceSha`。
- 上传意向和结果分别写进 Records 的 `upload-start` 和 `upload-result`，键都是占用键。
- cloud 的 `export-start` 不带手动 schema，所以 `import_package()` 不会把它导向手动恢复；`delivery-recovery` 固定 `RELEASE_SIGNING_MODE: manual`，也不处理它。

**状态判定**：只读 Records、Actions 和 Apple，按顺序取第一个匹配的状态。

| 状态 | 判定 | 路线 |
| --- | --- | --- |
| C0 | 无 `export-start` | 未占用，按第 8 节重推 |
| C1 | 有 `export-start`，无 `package` | `retire`：IPA 未封存，上传 job 不会启动。只读查询 ASC，确认没有 `A.B.C (N)` 后记录作废，用 N+1 打新 tag |
| C2 | 有 `package`，无 `upload-start`，工件未过期且 digest 一致，原准入线的 tip 仍等于原 `sourceSha` | `upload`：上传同一份原 IPA |
| C2x | 有 `package`，无 `upload-start`，工件已过期、缺失或 digest 不符，或原准入线已前进 | `retire` |
| C3 | 有 `upload-start`，无 `upload-result` | `reconcile`：只读对账，不重传 |
| C4 | 有 `upload-result` | 已上传；按第 8 节做 Status、Wait、Distribute |

**各路线规则**

- **C1 不复用 N**：同一运行只允许 attempt 1。如果新运行要复用 N，需要像 `external_beta_export_start()` 那样做一次性替换占用。作废只损失一个号，所以 v1 直接作废。
- **C2 上传前检查**：`tag-delivery` 记录与原运行一致；`package` 记录的 `origin.runId` 等于记录中的 run ID；工件 ID、digest 一致且未过期；manifest SHA-256 一致；ASC 没有 `A.B.C (N)`；`check_new_upload_runs` 没有未决上传；当前 HEAD 等于原 `sourceSha`。通过后沿用现有 Full → Upload（`import` + `store`，`PACKAGE_RUN_ID` 指向原运行），先写 `upload-start` 再上传。
- **C3 对账**：用 GET 查询 `A.B.C (N)`。
  - Apple 有该 build，且按恢复 SDD 的 SHA-256 / MD5 规则与密封 IPA 一致：补写 `upload-result`（标记为对账得出），进入 C4。
  - Apple 有该 build，但校验不一致：停止，报警，人工调查，不做任何写操作。
  - Apple 没有该 build：无法证明传输没有开始，不重传。至少 60 分钟后用 Status Wait 再查一次；仍然没有，就作废 N。之后如果 N 迟到出现在 TestFlight，只记录，不分发。
- **不绑定原机**：判定 job 在 `ubuntu-24.04` 上运行，使用 `aegis-ios-store`（只读 ASC），不加载签名 secret。C2 的上传仍需要 Xcode，在共享标签 `AEGIS_IOS_RUNNER_LABEL` 的任意 Mac 上运行。包的身份由 digest 和 manifest 锁定，与机器无关。
- **入口**：沿用 Simple / Full 的 `恢复交付`，由 Admin 手动 dispatch，并填写原 run ID。admission 按占用记录分流：带手动 schema 的走现有 manual 恢复；否则原运行必须是 `push` 事件、ref 为 `refs/tags/candidate/ios/v…`，并且在 `tag-delivery` 中有记录，此时走 cloud 判定。
- **源码一致**：`import_package()` 要求检出的 HEAD 等于原 `sourceSha`，而 dispatch 只能来自准入线分支（tag ref 无法 dispatch，见 §2）。所以恢复 dispatch 必须在原准入线上发起，并且只有在该线 tip 仍等于原 `sourceSha` 时才走 C2；线一旦前进，就按 C2x 作废 N。v1 不新增签出原 `sourceSha` 的只上传路径。
- **并发与重跑**：使用同一个并发组 `ios-delivery-<repo>`，只允许 attempt 1。
- **期限**：C2 的窗口是“原运行起 30 天（包工件保留期）”和“原准入线前进之前”中先到的那个，过期一律作废。`tag-delivery` 记录写入 `artifactExpiresAt`，run summary 提示截止时间，并提醒恢复完成前不要合并到该线。
- **通道后续**：恢复只到上传结果。alpha / beta 的内部分发由 Admin 用 Full 的 Distribute 完成，组取 `tag-delivery` 中记录的值；beta 外部组仍需 Environment 审批；release 不变。v1 不自动续跑分发。
- **作废记录**：不删除任何 Records，只把 `tag-delivery` 的 `status` 写成 `retired`，并记录原因和判定 run ID。high-water 已经是 N，下一个 tag 自然用 N+1。
- **Records 类型**：`product_delivery.py` 的类型白名单（第 57 行）目前只有 `export-start`、`package`、`upload-start`、`upload-result`、`archive-recovery`、`manual-sealed`，实现时要加入 `tag-delivery` 和 `build-high-water`。

**不在 v1 范围**：用同一 N 重新导出、工件过期后的恢复、private Alpha 和 `external-beta`。

**与恢复 SDD 的关系**：恢复 SDD 第 9 行的 cloud 规则（有上传意向就只读对账；已封存且未开始上传，就凭原回执走 Full → Upload）仍然成立，本节补充了状态判定、入口和期限。恢复 SDD 属于 PR #531，本 PR 不改它；实现时在恢复 SDD 中加一行指向本节。

## 9. 审计

- 每次 tag 交付写入 Records 类型 `tag-delivery`，以 tag 为键。字段：tag、tag 对象 SHA、推送者 ID 与 login、源码 SHA 与 tree、通道、签名方式、`A.B.C`、N、占用键、IPA 的 SHA-256 和 MD5、交付回执、包工件 ID / digest / `artifactExpiresAt`、ASC build ID、分发组、run ID 与 attempt、`status`（`delivered` / `recovered` / `retired`）、恢复或作废的 run ID 与原因。
- run summary 输出同样的字段。
- high-water 每次变更都记录旧值、新值和 run ID。

## 10. 测试矩阵

`test_ios_release_matrix` 现有 13 个用例必须继续通过。新增：

1. 三个通道的合法 tag 解析出正确的 profile、`A.B.C`、N。
2. 前导零、三段号、五段号、缺通道后缀、大写后缀被拒绝。
3. 旧语法在迁移期仍只产生 `github-draft`。
4. 开关未包含该通道时拒绝。
5. `A.B.C` 与 project.yml 不一致时拒绝；两段 `1.1` 补零后等于 `1.1.0`。
6. N 等于或小于 high-water 时拒绝。
7. N 小于历史 tag 或 ASC 最大 build 时拒绝。
8. 占用键已存在（删 tag 后重推）时拒绝。
9. 被拒绝的 tag 不写占用、不改 high-water。
10. release 版本低于已公开 release 时拒绝。
11. 非 Admin 推送者被 operator 拒绝。
12. tag 指向非准入线 tip 时拒绝。
13. 质量未完成时等待，超时失败且不占用。
14. push 事件的 `package-upload` 重跑被拒绝。
15. 来自 `main` 的 push `package-upload` 标记为可恢复，并绑定原签名 Mac。
16. alpha 不能分发到外部组。
17. beta 外部分发在 Environment 未批准时不执行。
18. 注解 tag 指定 `manual` 时走手动签名，`sourceSha` 不一致时拒绝。
19. cloud C1（有 `export-start`、无 `package`）判定为 `retire`，不调用任何上传。
20. cloud C2 在工件有效期内判定为 `upload`，上传的是原 IPA；digest 或 manifest 不一致时拒绝。
21. cloud C2x（工件过期或缺失）判定为 `retire`。
22. cloud C3 只发 GET；Apple 有该 build 且校验一致时补写 `upload-result`，不一致时停止且不写。
23. cloud C3 中 Apple 没有该 build 时不重传；复查后仍没有就作废 N。
24. 原运行为 tag push 时接受恢复；检出 HEAD 不等于原 `sourceSha` 时拒绝。
25. cloud 恢复不要求原签名 runner 标签；带手动 schema 的占用仍进入 manual 恢复。
26. 同一占用键的两次恢复并发时，后一次被拒绝。
27. Records 类型白名单接受 `tag-delivery` 和 `build-high-water`，其他未知类型仍被拒绝。
28. `releases/ios/1.1` 上的 `v1.1.1.N-release` 被接受；同一条线上的 `v1.2.0.N-release` 被拒绝。
29. main 上的 tag 落进现存维护线的 `A.B` 时被拒绝。
30. 维护线上的 alpha tag 被拒绝。
31. 已移出准入线清单的线，其 tag 被拒绝。
32. 维护线和 main 交替打 tag 时，N 必须跨线单调递增。
33. cloud C2 在原准入线已前进时判定为 C2x，不上传。
34. `ios-release-lines.json` 与 `quality.yml` 不一致时 contracts check 失败（现有检查，需覆盖新增线）。

## 11. 开放问题（已拍板）

2026-12-08 用户决定：9 项全部采用推荐选项。

| # | 决定 |
| --- | --- |
| 1 | tag 格式 `candidate/ios/vA.B.C.N-<channel>`，复用现有触发器和规则集 |
| 2 | N 在 iOS 内全局递增 |
| 3 | 只校验 `project.yml` 的 `MARKETING_VERSION` |
| 4 | beta 上传后自动进内部组；外部组分发需 Environment 审批 |
| 5 | 继续在自托管 Mac 签名，恢复时绑定原机 |
| 6 | 源码门禁保持“等于准入线 tip” |
| 7 | release v1 只上传到内部 TestFlight |
| 8 | 规则集保持 Admin `always` bypass |
| 9 | 把恢复扩展到 cloud 签名路径，规则见 §8.1 |
| 10 | 维护线采用“main 打 tag + 按需开长期次版本线 + 先进 main 再 `cherry-pick -x`”，规则见 §7.1 |
| 11 | cloud C2 只在原准入线 tip 仍等于原 `sourceSha` 时可用，否则作废 N（A1）；不做签出原提交的只上传路径（A2） |

以下保留原始选项，供追溯。

1. **tag 格式**：`candidate/ios/vA.B.C.N-<channel>`（推荐，复用现有触发器和规则集），还是新建 `release/ios/...` 命名空间（名字更直观，但要新增触发器、规则集和 operator 放行）。
2. **N 的范围**：全局递增（推荐，和 macOS 一致，也满足 Apple 每个版本内 build 递增的要求），还是只在每个 `A.B.C` 内递增。
3. **project.yml 校验**：只校验 `MARKETING_VERSION`（推荐），还是两者都校验（每次发版都要先提交），或者都不校验（tag 完全决定版本）。
4. **beta 外部分发**：上传后自动进内部组，外部组需 Environment 审批（推荐）；还是 beta tag 直接提交外部 Beta 审核；或者 beta 只做内部组。
5. **签名位置**：保留自托管 Mac + 原机绑定（推荐，复用恢复 SDD），还是参照 macOS stable 改到托管 runner 签名（需要把证书和 profile 放进 Environment secret，并重写恢复规则）。
6. **源码门禁**：保留“等于准入线 tip”（推荐，最严格；main 在 tag 和 admission 之间前进时会失败，需要换新 tag），还是放宽为“准入线 tip 的祖先且同 SHA 质量通过”。
7. **release 后续**：v1 只上传到内部 TestFlight（推荐），还是 Wait 后自动生成 GitHub Release Preview。
8. **规则集 bypass**：保持 Admin `always`（推荐，便于删除错误 tag，靠占用记录防止重复交付），还是禁止所有人更新和删除。
9. **cloud 签名的恢复**：把恢复 SDD 扩展到 cloud 路径（推荐，否则默认 tag 交付中断只能作废 N），还是 tag 默认改用 `manual`（复用现有恢复，但依赖原签名 Mac 和私有导出），还是接受 cloud 中断就作废 N。
10. **维护分支模型**：main 打 tag + 按需开长期次版本线并 backport（推荐）；只有 main 和 tag（无处落热修，且 tag ref 无法 dispatch）；短期 release 分支，发完即删（上线后热修要重建）；按环境分支（与 tag 通道后缀重复，并且依赖回流）。
11. **线前进后的 cloud 恢复**：A1 作废 N（推荐，不改 workflow）；A2 新增签出原 `sourceSha` 的只上传路径（要改 workflow、preflight 和 operator，需单独设计）。

## 12. 外部来源

- Apple，CFBundleVersion：https://developer.apple.com/documentation/bundleresources/information-property-list/cfbundleversion
- Apple，CFBundleShortVersionString：https://developer.apple.com/documentation/bundleresources/information-property-list/cfbundleshortversionstring
- DuckDuckGo `ios_alpha.yml`（push main 自动 match 签名并上传内部 TestFlight 组）：https://github.com/duckduckgo/apple-browsers/blob/main/.github/workflows/ios_alpha.yml
- DuckDuckGo `ios_promote_testflight.yml`（手动从 TestFlight 推到 App Store）：https://github.com/duckduckgo/apple-browsers/blob/main/.github/workflows/ios_promote_testflight.yml
- Bitwarden `_version.yml`（build = `GITHUB_RUN_NUMBER` + base）：https://github.com/bitwarden/ios/blob/main/.github/workflows/_version.yml
- Element X `ci_scripts/ci_post_xcodebuild.sh`（Xcode Cloud 签名上传）：https://github.com/element-hq/element-x-ios/blob/main/ci_scripts/ci_post_xcodebuild.sh
- 维护线做法调研：先进 main 再 backport 的有 Firefox iOS（Mergify）、Immich（backport-action）、Nextcloud Talk、Artsy、Wikipedia iOS、Expensify；从 release 分支流回 main 的有 Wire、DuckDuckGo；Signal 使用全局第四段的四段 tag 加 `-beta` / `-internal` 后缀。
  - Firefox iOS：https://github.com/mozilla-mobile/firefox-ios
  - Wikipedia iOS：https://github.com/wikimedia/wikipedia-ios
  - Signal iOS：https://github.com/signalapp/Signal-iOS
  - DuckDuckGo Apple Browsers：https://github.com/duckduckgo/apple-browsers

本次未核实：Apple TestFlight Beta 审核的具体触发规则、ASC 是否要求跨版本 build 递增、规则集 27531534 的匹配范围、`releases/ios/*` 是否受分支规则集保护、ASC 上 1.1.0 的实际最大 build。实现前需要核实。

## 13. Review 记录

- 第 1 轮（当前会话模型，用户指定替代 `gpt-6.2-astra` / `high`；与作者是同一会话，不算独立 review）：
  - 已修：`ios-runner.py:152` 的含义写错（它是启动器禁用，不是拒绝换机）；两处行号偏差。
  - 已补：ASC 最大 build 查询需要 store Environment；Records CAS 未核实；cloud 默认签名不在现有可恢复范围内（开放问题 9）。
  - 遗留：源码门禁在质量等待期间 main 前进会失败，取决于开放问题 6。
- 待做：astra 额度恢复后做一次独立 review。
- 2026-12-08：第 11 节 9 项按推荐拍板；新增四段版本号映射文档的英文版和繁体版，并加入 `docs/README*` 索引。
- 2026-12-08（v0.3，当前会话模型，用户指定替代 `gpt-6.2-astra` / `high`，不算独立 review）：新增 §8.1 cloud 签名路径的恢复；更新 §6、§8、§9、§10（新增用例 19–27）和 §11 第 9 项。未核实项：tag ref 上能否 dispatch。
- 2026-12-08（v0.4，当前会话模型，用户指定替代 `gpt-6.2-astra` / `high`，不算独立 review）：核实 tag ref 无法 dispatch，写入 §2；新增 §7.1 维护线；迁移目标改为 `"1.1.0"`，首个 N 下限改为 200 和 ASC 最大值；§8.1 C2 改为 A1 窗口；§3.6 新增 4 条拒绝规则，§10 新增用例 28–34，§11 新增第 10、11 项。
