# iOS 持续交付

[English](ios-cd.md) · 简体中文 · [繁體中文](ios-cd.zh-TW.md)

PR 合并到上游 `gcsagroup/aegis-browser` 的 main 后，先查看该提交的 CI。交付准入要求上游同一源码 SHA 的质量检查通过。管理员决定何时打包或上传 TestFlight，测试分发和公开发布各自审批。[源码准入](../../scripts/ci/ios-release-preflight.mjs)

## 自动触发

- 普通分支 push 和 PR 按各工作流的分支、仓库和变更范围运行验证。开发 fork 无 CD：`ios-fork-access.yml` 仅保留 Access 合约与模拟器测试，上游自测 Alpha 归档独立在 `ios-alpha-internal-archive.yml`；`ios-release-validation.yml` 检查交付合同及适用的集成测试，其 `ios-archive` 与受保护的手动 **cloud-poc** 仅允许规范上游 `gcsagroup/aegis-browser`（**cloud-poc** 先核对冻结源码与 Admin，再归档并导出云签名 Beta IPA，显式选择 **upload** 后实际上传 TestFlight 并等待 Apple 处理）。[Release Validation](../../.github/workflows/ios-release-validation.yml) · [Fork Access](../../.github/workflows/ios-fork-access.yml) · [Alpha Internal Archive](../../.github/workflows/ios-alpha-internal-archive.yml)
- iOS 的两套定时工作流只刷新 GeoSite 数据，有变动时提出 PR。上游定时任务须先确认 fork 的旧任务已由人工停用。通用 Promotion Orchestrator 处理 fork develop 到上游 main 的源码提升及回流，不会调用 iOS 打包或发布。[fork 刷新](../../.github/workflows/ios-geosite-refresh.yml) · [上游刷新](../../.github/workflows/ios-geosite-refresh-upstream.yml) · [Promotion Orchestrator](../../.github/workflows/promotion-orchestrator.yml)
- 候选 Tag 是独立的 push 入口。Admin 在获准源码上创建 `candidate/ios/<version>-<alpha|beta|release>.<build>` 后自动打包到私有 GitHub Draft，流程在草稿处结束。Tag 受独立规则保护。[Simple 与候选 Tag](../../.github/workflows/ios-delivery.yml) · [Tag 规则](../../.github/ios-candidate-admin-ruleset.json)
- 旧格式只创建私有 Draft。新格式 `candidate/ios/vA.B.C.N-<channel>` 默认关闭。启用通道后，Admin 推送且源码和工程版本匹配时才可上传 TestFlight 并内部分发。Beta 外测须单独审批。见[操作指南](ios-delivery-actions.md)。

## 人工交付阶段

| 阶段 | 入口、条件与结果 |
| --- | --- |
| 签名打包 | Admin 在 Simple 或 Full 选择产品、版本及未占用的 build。`Package` 生成 IPA、dSYM 和 manifest。`Package and upload` 将同一新包上传 TestFlight。新包默认 cloud；显式 manual 使用分发证书和 profiles。 |
| 确认 Apple 处理结果 | Simple 的 `Status` 或 `Wait` 按准确版本/build 只读查询。有效且未过期的 build、内测可用、测试组分发和设备实际运行是不同证据。`Release Wait` 在上游 main 为 GitHub Release 生成独立的精简 Apple 回执。 |
| 恢复中断的交付 | 已登记的 main 手动签名 **Package and upload** 从 **Simple → 恢复交付** 输入版本/build 和原占号 run ID。工作流绑定原签名机；已有上传意向或 Apple 状态不明时只读对账。cloud 交付中断后，先核对原回执与 Apple 状态。已有上传意向时只读对账。新格式 Tag 走 **Simple → 恢复交付**，填写原 run ID。若非 Tag 的 cloud IPA 已封存且能证明尚未开始上传，原源码、工件、Apple 状态及防重传检查通过后，可凭原交付回执走 **Full → Upload** 上传同一份 IPA。只有决定改用 manual 重新打包时，才选未占用的 build 和新 run ID。 |
| 说明、合规与测试分发 | Full 调用 Simple 的可复用后端。已有包的写操作需要完整 Delivery receipt 及相应的输入或测试组。外测分发会请求 Beta App Review，须单独授权。正式 App Store 送审是 Release 专用的显式本地阶段。 |
| 公开 GitHub Release | Admin 从 Bot 控制器单独选择预览、发布 prerelease 或将已有 prerelease 提升至 stable。子工作流只接受获准 App 代表原 Admin 的派发，核对 Release 原包、成功上传及新鲜的 `Release Wait` 证据。稳定版还须通过生产环境审核，沿用同一 Tag 和资产。GitHub 发布和 App Store 发布独立授权。 |

Alpha 仅内测，上传后核对 `INTERNAL_ONLY`。Beta 可内外测，禁止生产和正式送审。Release 可进入各目的地，每阶段显式授权。Beta 和 Release 的 Apple 受众均为 `APP_STORE_ELIGIBLE`，以封存 manifest 确认产品身份。[操作指南](ios-release.zh-CN.md) · [表单与回执](ios-delivery-actions.md) · [恢复 SDD](../plans/ios-delivery-recovery-sdd/SDD.zh-CN.md)

## 权限与验收

Simple、Full、Bot 控制器、GitHub Release 子工作流、开发签名验证、空上传清理均提供 `workflow_dispatch`。人工入口核验 Admin；Bot 在获批控制器下以固定 App 身份执行获准操作。Bot 的 **Package and upload** 成功后会自动派发只读 **Wait**；GitHub Release 操作则先派发 **Release Wait**，把该次 run ID 交给发布工作流。开发验证在专用 Mac 上核对 Development 签名和 IPA。清理操作仅在 Apple 无 build 且仅有一条无文件、无上传日期、无错误的 `AWAITING_UPLOAD` 预留时删除该预留。[Full](../../.github/workflows/ios-delivery-full.yml) · [Bot 控制器](../../.github/workflows/ios-delivery-bot.yml) · [Bot 设计](../specs/2026-11-17-ios-delivery-bot-design.md) · [GitHub Release](../../.github/workflows/ios-github-release.yml) · [开发验证](../../.github/workflows/ios-development-verification.yml) · [清理空上传](../../.github/workflows/ios-clear-empty-upload.yml)

离线矩阵覆盖表单、runner、候选 Tag、恢复、Apple 回执和发布准入。真实签名机、TestFlight 上传与状态读回需另行批准，外测、正式送审或公开发布也各需授权。[交付测试矩阵](../../scripts/release/test_ios_release_matrix.py) · [公开发布证据与审批](ios-github-public-releases.md)
