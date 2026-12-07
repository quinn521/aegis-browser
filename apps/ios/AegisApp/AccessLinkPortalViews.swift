import AccessKit
import SwiftUI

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

/// Simplified v1 Beta automatic rule sources section (Community whole-set + GCSA portal rules).
/// Excludes per-category breakdown and custom local rule import in v1 Beta.
struct AccessLinkDualRuleSourcesSection: View {
    @ObservedObject var portal: AccessLinkPortalSession
    @Binding var communityEnabled: Bool
    @Binding var gcsaEnabled: Bool
    let communityVersion: String
    let communityUpdatedAt: String
    let communityEntryCount: Int
    @State private var refreshingGcsa = false

    var body: some View {
        Section {
            Toggle("社区规则（全量跨地区）", isOn: $communityEnabled)
                .accessibilityIdentifier("website-acceleration-source-community")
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
            Text("任一已启用来源的直连条目优先于代理条目；门户域名始终直连。")
        }
    }
}
