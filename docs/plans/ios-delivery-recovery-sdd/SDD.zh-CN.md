# Aegis iOS 手动签名交付恢复 SDD

基线为 2026-12-08 核对的 `origin/main`，commit `8a28e6eb313707d051b6cacd1e1ad4a27564e038`，tree `9c37a142b2995cae0832b43645bd6a4cfb5eb0f4`。本文描述上游 `gcsagroup/aegis-browser` 的手动签名 TestFlight 交付。外测分发、正式送审和公开发布各有独立入口与授权。参见 [iOS CD 总览](../../development/ios-cd.zh-CN.md)。

## 操作与版本

在上游 main 选择 **Package and upload / manual**。占号后的交付中断时，新开一次 **Simple → 恢复交付**，输入版本、整数 build 和首次占号的 GitHub run ID。产品、受众、包型与签名机从原占号记录读回。每次尝试记录 UTC、GitHub run/attempt、源码 SHA/tree、签名身份、归档设置及适用的输入摘要。同一应用、平台、版本和整数 build 共用一个占号键。UTC 和 run/attempt 区分尝试，三份 bundle 及 IPA 文件名保留正式 build，例如 `Aegis-alpha-1.1.0-39-ios.ipa`。[Apple 构建识别说明](https://developer.apple.com/help/app-store-connect/manage-builds/upload-builds/)

新包默认使用 cloud。上游 main 的 manual **Package and upload** 和显式 manual 的新格式 Tag 登记手动恢复所需的原签名机、证书和 profile 身份及本地封存证据。`delivery-recovery` 和复用其环境的 `private-alpha-recovery` 固定 `RELEASE_SIGNING_MODE: manual`；恢复入口还会核对原占号的 schema 和 run ID。cloud 包不进入此手动恢复入口。cloud 交付中断后，先核对原回执与 Apple 状态。已有上传意向时只读对账。若非 Tag 的原 cloud IPA 已封存且能证明尚未开始上传，原源码、工件、Apple 状态及防重传检查通过后，可凭原交付回执走 **Full → Upload** 上传同一份 IPA。只有决定改用 manual 重新打包时，才选未占用的 build 和新 run ID。新格式 Tag 触发的 cloud 路径走 Simple → 恢复交付，按状态 C0–C4 恢复，见 [iOS Tag 触发交付 SDD §8.1](../ios-tag-delivery/SDD.zh-CN.md)。[工作流](../../../.github/workflows/ios-delivery.yml) · [计划与占号解析](../../../scripts/release/ios-delivery-plan.py) · [签名与回退](../../development/ios-release.zh-CN.md)

### 准入的产品与包型

| 产品 | 恢复包型 | 原签名机与输入 |
| --- | --- | --- |
| Alpha | `standard` | 共享签名 Mac，标准内测包 |
| Alpha | `private-alpha` | 专用签名 Mac，核验受保护订阅节点与实时额度 |
| Alpha | `private-alpha-presets` | 与 Beta 共用签名 Mac，核验批准的预置目录摘要，包内不得保留订阅额度描述 |
| Beta | `standard` | 共享签名 Mac，标准 Beta |
| Beta | `external-beta` | 共享签名 Mac，复核原外测目录密文、批准摘要与签名 |
| Release | `standard` | 共享签名 Mac，导出验证排除测试预置 |

以上为矩阵的 `ADMITTED_MANUAL_PAIRS`。Alpha 仅限内测，Apple 受众为 `INTERNAL_ONLY`。Beta 与 Release 均为 `APP_STORE_ELIGIBLE`，产品身份以原占号和 manifest 为准。预置 Alpha 的路由与 Release 的排除检查见 `d935ffac`、`fdc9b29f`。[计划与路由](../../../scripts/release/ios-delivery-plan.py) · [IPA 验证](../../../scripts/release/verify-ipa.py)

## 恢复判定

先读唯一上传意向、结果及 Apple 精确版本/build 的 build 与上传清单。补封、续传和重建都要求当前源码的 SHA 和 tree 与原占号记录一致。若 main 已变化，但已有上传意向或 Apple 已占用该号，仍可从通过当前准入的 main 只读对账。

| 证据 | 处理 |
| --- | --- |
| 已有上传意向或结果，或 Apple 未能证实同号为空 | 只读对账。已有意向但暂时看不到上传时最多查询 120 秒。超时、读取不完整、仅有预留、来源冲突均不得重传。 |
| 原归档已终止，作业清单证明从未上传，Apple 同号空闲，原包已封存 | 复验原 producer、IPA、dSYM、manifest、签名、受众及输入后续传原包。普通包额外要求原打包和封存作业成功，且不可变 Actions 工件 ID、摘要和有效期均匹配。 |
| 原尝试留有导出痕迹，封存不完整 | 尝试恢复封存。仅完整、验证通过的原包可以继续；半写 IPA、矛盾或缺失的证据留在原机。 |
| 原归档失败或中断，GitHub 完整清单证明未上传，无封存或导出痕迹，Apple 同号空闲 | 允许竞争一次同号重建。重新验证同一源码、归档设置、签名及输入，并检查 GeoSite 时效。若发现原作业迟到的导出，停止并保留两次尝试。 |

Apple 对账先把 build ID 与对应的 upload 关联，再核对原上传意向和唯一匹配的 IPA 文件回执。在 Apple 提供文件名、大小或多个摘要时，已提供的值均须相符。Apple 提供 SHA-256 时对照封存摘要。若 altool 只有 MD5，须在原签名机找到正式文件名和大小一致的 IPA，在同一次读取中验证其封存 SHA-256 并计算 MD5，再与 Apple 比对。MD5 仅用于关联该回执。只有来源吻合、Apple 报告 `VALID`、未过期、受众匹配且内测状态可用，才报告 `testflight_build_available`。有悬而未决的上传意向且失败记录无法归属时保持结果未知；确认为本次失败后改用新 build。见 `fe085896`、`1ae21cfa`。[Apple 清单读取](../../../fastlane/lib/ios_lifecycle.rb) · [本地 IPA 核对](../../../scripts/release/ios-action.py) · [对账状态机](../../../scripts/release/ios_manual_delivery.py)

## 原机与最终发送

原签名机在 `~/.local/share/aegis-ios-manual-delivery/VERSION/BUILD/UTC-runID-ATTEMPT/package/` 保留原包。中断时归档暂存区的导出痕迹也用于判定。首次归档绑定 team、证书指纹、三份 profile 名称的摘要，以及 runner 名称和本地主机标记。恢复按占号记录及机器专属标签调度，并复核实际 runner 和主机身份。原机离线时等待原机，身份、签名或证据不符时阻止同号写入并保留现场。`ios-runner.py` 在 Admin 校验后直接拒绝启动；不得换机、手工注册同标签 runner 或迁移原包绕过绑定。**Status / Wait** 仍可独立查询 Apple。见 `6bbf1b61`、`f4e8f2e7`。[原机校验](../../../scripts/release/ios_manual_delivery.py) · [启动入口](../../../scripts/release/ios-runner.py)

发送前核对相同版本/build 的并发及历史运行。只有证实恢复请求排在当前写入者之后，或证明被拒绝的尝试在上传前已停止，才可排除冲突。状态不明的尝试继续阻塞。见 `2384e2f3`。[运行与作业核对](../../../scripts/release/ios-action.py)

上传器在作业私有临时目录内创建保留正式文件名的只读 IPA 副本，并按封存 SHA-256 校验。快照固定后，再读 Apple 占用状态和当前准入，创建并读回唯一上传意向。在调用 altool 的最终发送边界，重验当前运行、授权与来源、原机身份、迟到的导出证据以及原文件和快照身份。只有全部通过才发送该快照，成功结果也以实际上传的快照核对。此阶段中断后按意向只读对账。见 `70804f9f`、`349b0744`、`f887a858`、`9373f379`、`e9a2f309`、`72b9c449`、`fc7067e2`。[发送顺序](../../../fastlane/lib/stores.rb) · [意向与快照验证](../../../scripts/release/ios-durable.py)

## 验证与验收

以下为[离线矩阵](../../../scripts/release/test_ios_release_matrix.py)的测试方法。历史 (34)/(37)/(38) 仅供离线回放。

| 验证项 | 方法 |
| --- | --- |
| Simple 操作、产品、签名模式、私有包与分支组合 | `test_simple_dispatch_full_cartesian_product` |
| 原机绑定与专属标签 | `test_runner_affinity_cartesian_matrix` |
| 候选 Tag 固定版本/build，遍历三种产品，验证私有 Draft 目标、默认 cloud 及 cloud/manual 注释，拒绝手动覆盖和 Full 入口 | `test_candidate_tag_push_cartesian_matrix` |
| Full 操作、打包入口和回执；已登记手动包拒绝 Full Upload | `test_full_operation_product_entrypoint_and_receipt_cartesian_product`、`test_enrolled_manual_package_blocks_full_upload_and_requires_recover_delivery` |
| 产品与恢复包型 | `test_profile_and_recovery_kind_cartesian_product` |
| 六种组合的重建、补封、续传与对账 | `test_recovery_route_state_machine_across_all_admitted_kinds` |
| Apple 回执关联、SHA-256/MD5 和不确定结果 | `test_apple_reconciliation_outcome_cartesian_matrix` |
| 标准包、订阅额度与预置核验 | `test_manual_preflight_quota_vs_preset_and_standard_matrix` |
| GitHub Release 证据、预发布与正式提升、同 run 或恢复后的不同上传 run | `test_github_release_evidence_cartesian_matrix`、`test_github_release_prerelease_then_promote_stable_and_preview_only_guard`、`test_extract_package_same_run_vs_recovered_separate_upload` |
| Bot 控制器准入 | `test_bot_controller_admission_cartesian_matrix` |

真实签名机与 TestFlight 验收需另行批准并分配未占用的测试号，分别记录原包、上传回执和 Apple 状态。外测分发、正式送审与公开发布仍须分别授权。
