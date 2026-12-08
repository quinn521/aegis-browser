import AccessKit
import BrowserKit
import SwiftUI
import UniformTypeIdentifiers

private struct AccessLinkPortalSessionEnvironmentKey: EnvironmentKey {
    static let defaultValue: AccessLinkPortalSession? = nil
}

extension EnvironmentValues {
    var accessLinkPortalSession: AccessLinkPortalSession? {
        get { self[AccessLinkPortalSessionEnvironmentKey.self] }
        set { self[AccessLinkPortalSessionEnvironmentKey.self] = newValue }
    }
}

/// Read-only Aegis Link account & permanent quota summary card for `AccessUsagePage`.
/// Shields all node IDs, node names, latencies, and egress details from the user.
struct AccessLinkPortalUsageView: View {
    @ObservedObject var portal: AccessLinkPortalSession
    @Environment(\.scenePhase) private var scenePhase

    var body: some View {
        Section("账号与额度") {
            switch portal.state {
            case .disabledByChannel:
                Text("当前版本未开放账号加速测试。")
                    .foregroundStyle(.secondary)
                    .accessibilityIdentifier("access-link-usage-disabled")
            case .signedOut:
                ContentUnavailableView {
                    Label("尚未登录 Aegis Link 账号", systemImage: "person.crop.circle")
                } description: {
                    Text("登录后可获取网站加速授权与流量额度。")
                }
                .accessibilityIdentifier("access-link-usage-signed-out")
                LabeledContent("已用流量", value: AccessLinkSubscriptionSummary.placeholderDisplay)
                    .accessibilityIdentifier("access-link-usage-used")
                LabeledContent("剩余流量", value: AccessLinkSubscriptionSummary.placeholderDisplay)
                    .accessibilityIdentifier("access-link-usage-remaining")
            case .loading:
                HStack {
                    Text("正在同步账号与额度…")
                    Spacer()
                    ProgressView()
                }
                .accessibilityIdentifier("access-link-usage-loading")
                LabeledContent("已用流量", value: AccessLinkSubscriptionSummary.placeholderDisplay)
                    .accessibilityIdentifier("access-link-usage-used")
                LabeledContent("剩余流量", value: AccessLinkSubscriptionSummary.placeholderDisplay)
                    .accessibilityIdentifier("access-link-usage-remaining")
            case .unavailable:
                Text("账号服务暂时不可用，请稍后重试。")
                    .foregroundStyle(.secondary)
                    .accessibilityIdentifier("access-link-usage-unavailable")
                LabeledContent("已用流量", value: portal.subscriptionSummary?.usedBytesDisplay ?? AccessLinkSubscriptionSummary.placeholderDisplay)
                    .accessibilityIdentifier("access-link-usage-used")
                LabeledContent("剩余流量", value: portal.subscriptionSummary?.remainingBytesDisplay ?? AccessLinkSubscriptionSummary.placeholderDisplay)
                    .accessibilityIdentifier("access-link-usage-remaining")
            case .ready(let accountID, let displayName):
                LabeledContent("当前账号", value: displayName ?? accountID)
                    .accessibilityIdentifier("access-link-account-identity")
                if let summary = portal.subscriptionSummary {
                    LabeledContent("套餐", value: summary.planName ?? AccessLinkSubscriptionSummary.placeholderDisplay)
                        .accessibilityIdentifier("access-link-plan-name")
                    LabeledContent("状态", value: localizedState(summary.state))
                        .accessibilityIdentifier("access-link-plan-state")
                    LabeledContent("到期时间", value: summary.endAt ?? AccessLinkSubscriptionSummary.placeholderDisplay)
                        .accessibilityIdentifier("access-link-plan-end")
                    LabeledContent("已用流量", value: summary.usedBytesDisplay)
                        .accessibilityIdentifier("access-link-usage-used")
                    LabeledContent("剩余流量", value: summary.remainingBytesDisplay)
                        .accessibilityIdentifier("access-link-usage-remaining")
                } else {
                    LabeledContent("已用流量", value: AccessLinkSubscriptionSummary.placeholderDisplay)
                        .accessibilityIdentifier("access-link-usage-used")
                    LabeledContent("剩余流量", value: AccessLinkSubscriptionSummary.placeholderDisplay)
                        .accessibilityIdentifier("access-link-usage-remaining")
                }
            }

            if portal.state != .disabledByChannel && portal.state != .signedOut {
                Button {
                    _ = portal.refresh()
                } label: {
                    HStack {
                        Text("刷新额度")
                        if portal.isRefreshing { ProgressView() }
                    }
                }
                .disabled(portal.isRefreshing || scenePhase != .active)
                .accessibilityIdentifier("access-link-refresh")

                Button("退出账号", role: .destructive) {
                    Task { await portal.signOut(remoteLogout: true) }
                }
                .accessibilityIdentifier("access-link-signout")
            }
        }
    }

    private func localizedState(_ state: AccessLinkSubscriptionSummary.SubscriptionState) -> String {
        switch state {
        case .active:
            return "有效"
        case .exhausted:
            return "流量已耗尽"
        case .expired:
            return "套餐已到期"
        case .notSubscribed:
            return "未开通套餐"
        case .unknown:
            return "未知"
        }
    }
}

/// Automatic rule sources section:
/// - `DEV / Alpha / Beta`: Community GeoSite + GCSA portal rules.
/// - `DEV / Alpha` ONLY (`portal.supportsCategoriesAndCustomRuleImport`): per-category Community scope
///   (8 overseas + 2 Mainland categories) and local `.txt` custom rule import (max 2048 entries, whole-batch
///   validation, stored locally only, outranking Community & GCSA). Completely hidden on `Beta / Release`.
struct AccessLinkDualRuleSourcesSection: View {
    @ObservedObject var portal: AccessLinkPortalSession
    @ObservedObject var hostStores: AccessHostStoreCoordinator
    @ObservedObject var tab: BrowserTab
    @Binding var communityEnabled: Bool
    @Binding var gcsaEnabled: Bool
    let communityVersion: String
    let communityUpdatedAt: String
    let communityEntryCount: Int
    @State private var refreshingGcsa = false
    @State private var showingCustomImporter = false

    private var devAlphaExtensionsEnabled: Bool {
        portal.supportsCategoriesAndCustomRuleImport && hostStores.supportsCategoriesAndCustomRuleImport
    }

    var body: some View {
        Section {
            Toggle(devAlphaExtensionsEnabled ? "社区规则" : "社区规则（全量跨地区）", isOn: $communityEnabled)
                .accessibilityIdentifier("website-acceleration-source-community")
            if devAlphaExtensionsEnabled && communityEnabled {
                Picker("社区加速范围", selection: Binding(
                    get: { hostStores.communityRuleScope },
                    set: { hostStores.setCommunityRuleScope($0, for: tab) }
                )) {
                    Text("全量跨地区").tag(AccessOverseasSelection.Mode.all)
                    Text("按分类").tag(AccessOverseasSelection.Mode.categories)
                }
                .accessibilityIdentifier("website-acceleration-community-scope")

                if hostStores.communityRuleScope == .categories {
                    ForEach(AccessOverseasCategory.allCases, id: \.self) { category in
                        Toggle(Self.overseasCategoryTitle(category), isOn: Binding(
                            get: { hostStores.selectedOverseasCategories.contains(category) },
                            set: { hostStores.setOverseasCategory(category, enabled: $0, for: tab) }
                        ))
                        .accessibilityIdentifier("website-acceleration-overseas-cat-" + category.rawValue)
                    }
                    ForEach([AccessGeoSiteCategory.douban, AccessGeoSiteCategory.meituan], id: \.self) { category in
                        Toggle(Self.mainlandCategoryTitle(category), isOn: Binding(
                            get: { hostStores.selectedMainlandCategories.contains(category) },
                            set: { hostStores.setMainlandCategory(category, enabled: $0, for: tab) }
                        ))
                        .accessibilityIdentifier("website-acceleration-mainland-cat-" + category.rawValue)
                    }
                }
            }
            LabeledContent("社区版本", value: communityVersion)
                .font(.footnote)
                .foregroundStyle(.secondary)
            LabeledContent("社区更新时间", value: communityUpdatedAt)
                .font(.footnote)
                .foregroundStyle(.secondary)
            LabeledContent("社区条目数", value: "\(communityEntryCount)")
                .font(.footnote)
                .foregroundStyle(.secondary)
        } header: {
            Text("规则来源 · 社区")
        } footer: {
            Text("无需登录即可使用，命中跨地区规则时走连接服务，同地区站点保持原有连接。")
        }

        Section {
            Toggle("GCSA 规则", isOn: $gcsaEnabled)
                .disabled(!portal.isSignedIn)
                .accessibilityIdentifier("website-acceleration-source-gcsa")
            if portal.isSignedIn {
                let shortVer = portal.gcsaRules.map { String($0.version.prefix(15)) } ?? "—"
                LabeledContent("GCSA 版本", value: shortVer)
                    .font(.footnote)
                    .foregroundStyle(.secondary)
                LabeledContent("GCSA 更新时间", value: portal.gcsaRules?.updatedAtISO8601 ?? "—")
                    .font(.footnote)
                    .foregroundStyle(.secondary)
                LabeledContent("GCSA 条目数", value: portal.gcsaRules.map { "\($0.totalEntryCount)" } ?? "—")
                    .font(.footnote)
                    .foregroundStyle(.secondary)
                Button {
                    refreshingGcsa = true
                    Task {
                        _ = await portal.refreshGcsaRules()
                        refreshingGcsa = false
                    }
                } label: {
                    HStack {
                        Text("刷新 GCSA 规则")
                        if refreshingGcsa { ProgressView() }
                    }
                }
                .disabled(refreshingGcsa)
                .accessibilityIdentifier("website-acceleration-refresh-gcsa")
            } else {
                Text("需登录 Aegis Link 账号后启用；退出登录将自动停用。")
                    .font(.footnote)
                    .foregroundStyle(.secondary)
                    .accessibilityIdentifier("website-acceleration-gcsa-requires-login")
            }
        } header: {
            Text("规则来源 · GCSA")
        } footer: {
            Text("任一已启用社区/GCSA 来源的直连条目优先于代理条目；门户域名始终直连。")
        }

        if devAlphaExtensionsEnabled {
            Section {
                Toggle("启用本地导入规则", isOn: Binding(
                    get: { hostStores.customRulesEnabled && hostStores.customRules != nil },
                    set: { hostStores.setCustomRulesEnabled($0, for: tab) }
                ))
                .disabled(hostStores.customRules == nil)
                .accessibilityIdentifier("website-acceleration-source-custom")

                if let custom = hostStores.customRules {
                    LabeledContent("导入文件", value: custom.fileName.isEmpty ? "本地规则" : custom.fileName)
                        .font(.footnote)
                        .foregroundStyle(.secondary)
                    LabeledContent("本地版本", value: custom.version)
                        .font(.footnote)
                        .foregroundStyle(.secondary)
                    LabeledContent("导入时间", value: custom.updatedAtISO8601 ?? "—")
                        .font(.footnote)
                        .foregroundStyle(.secondary)
                    LabeledContent("有效条目数", value: "\(custom.totalEntryCount) / \(AccessCustomLocalRuleSet.maximumEntries)")
                        .font(.footnote)
                        .foregroundStyle(.secondary)
                }

                Button("导入本地 .txt 规则") {
                    showingCustomImporter = true
                }
                .accessibilityIdentifier("website-acceleration-import-custom")

                if hostStores.customRules != nil {
                    Button("清除已导入规则", role: .destructive) {
                        hostStores.clearCustomRules(for: tab)
                    }
                    .accessibilityIdentifier("website-acceleration-clear-custom")
                }

                if let errorText = hostStores.customRulesImportError, !errorText.isEmpty {
                    Text(errorText)
                        .font(.footnote)
                        .foregroundStyle(.red)
                        .accessibilityIdentifier("website-acceleration-custom-error")
                }
            } header: {
                Text("规则来源 · 自己导入（DEV / Alpha）")
            } footer: {
                Text("支持 +域名 / =精确代理 / -域名 / !精确直连（# 注释，上限 2048 条，任一行非法整批拒绝）；仅保存在本机不上传，优先级高于社区与 GCSA。")
            }
            .fileImporter(
                isPresented: $showingCustomImporter,
                allowedContentTypes: [.plainText, .text],
                allowsMultipleSelection: false
            ) { result in
                handleImportedFile(result)
            }
        }
    }

    private func handleImportedFile(_ result: Result<[URL], any Error>) {
        guard case .success(let urls) = result, let url = urls.first else {
            return
        }
        let accessed = url.startAccessingSecurityScopedResource()
        defer {
            if accessed { url.stopAccessingSecurityScopedResource() }
        }
        guard let data = try? Data(contentsOf: url, options: [.mappedIfSafe]) else {
            hostStores.recordCustomRulesFileError("导入失败：无法读取所选本地文件。")
            return
        }
        if data.count > AccessCustomLocalRuleSet.maximumBytes {
            hostStores.recordCustomRulesFileError("导入失败：文件超过 256 KiB 上限，整批未生效。")
            return
        }
        guard let text = String(data: data, encoding: .utf8) else {
            hostStores.recordCustomRulesFileError("导入失败：文件不是有效的 UTF-8 文本，整批未生效。")
            return
        }
        _ = hostStores.importCustomRules(text: text, fileName: url.lastPathComponent, for: tab)
    }

    private static func overseasCategoryTitle(_ category: AccessOverseasCategory) -> LocalizedStringKey {
        switch category {
        case .video: "视频与直播"
        case .ai: "AI 工具"
        case .web: "网页与搜索"
        case .social: "社交与通讯"
        case .news: "新闻资讯"
        case .development: "开发与代码"
        case .reference: "百科与学术"
        case .cloud: "办公与网盘"
        }
    }

    private static func mainlandCategoryTitle(_ category: AccessGeoSiteCategory) -> LocalizedStringKey {
        switch category {
        case .debian: "Debian"
        case .douban: "豆瓣"
        case .meituan: "美团"
        }
    }
}
