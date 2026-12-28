import AegisPolicyKit
import AgentKit
import BrowserKit
import Combine
import CryptoKit
import SwiftUI

/// 只检查单页中独立、肯定的票务条款。地图赠送和免票是两种资格，不能互相推导。
struct AdmissionEvidence: Equatable {
    let age: Int
    let adultPrice: String
    let entrySentence: String
    let mapSentence: String?
    let canCollectMap: Bool?

    // 问句须完整匹配单个孩子的实际周岁和票务问题。年龄前后的未知修饰保留原答。
    private static func statedAge(in question: String) -> Int? {
        let text = question.lowercased().split(whereSeparator: \.isWhitespace).joined(separator: " ")
        if let match = text.wholeMatch(of: #/
            (?:[请請][问問][，,]?\s*)? (?:(?:我家|我的)?(?:孩子|小孩|儿童|兒童|游客|遊客))?
            (?:今年|[刚剛][满滿]|已[经經]?[满滿]|[满滿]|正好)? \s* ([0-9]{1,2}) \s* [周週]?[岁歲]
            (?:的?(?:孩子|小孩|儿童|兒童|游客|遊客)|了)? \s* [，,]? \s*
            (?:能否|能|可以|是否|需要|要|需)? (?:免票|免费入场|免費入場|免费|免費|[买買]票|[购購]票|付[费費]|付多少[钱錢]?|票[价價]是多少)
            (?:[，,]?(?:和|[并並]|[还還]能)(?:[领領]取?|拿到)(?:免[费費])?地[图圖])?
            [吗嗎呢]? [？?。]?
            /#) { return Int(match.1) }
        guard let match = text.wholeMatch(of: #/
            (?:(?:can|does|is|what\sdoes|how\smuch\s(?:does|must))\s)?
            (?:(?:a|an|the|my)\s)?
            (?:(?:child|visitor|kid)\saged?\s([0-9]{1,2})(?:\syears?(?:\sold)?)?
              |([0-9]{1,2})[-\s]years?[-\s]old(?:\s(?:child|visitor|kid))?)
            \s(?:enter\s(?:for\s)?free|(?:admitted\s)?free|pay(?:\sfor\s(?:a\sticket|admission))?|need\sa\sticket)
            (?:\son\s(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday))?
            (?:\sand\s(?:get|receive)\sa\s(?:free\s)?(?:pocket\s)?map)?
            [?.]? (?:\scite\sboth\srules(?:\sin\schinese)?[.]?)?
            /#) else { return nil }
        return Int(match.1 ?? match.2 ?? "")
    }

    static func read(source: String, question: String) -> Self? {
        guard let age = statedAge(in: question), age < 18 else { return nil }
        let prices = source.matches(of: #/[$€£¥]\s*\d+(?:[.,]\d+)?|(?i:\b(?:USD|EUR|GBP)\s*\d+|\d+\s*(?:USD|EUR|GBP)\b)/#)
        guard prices.count == 1,
              let adult = source.firstMatch(of: #/(?i)\btickets? costs? ([$€£¥]\s*\d+(?:[.,]\d+)?) per adult\b/#),
              let entry = source.firstMatch(of: #/(?i)(?:^|[.!?\n])\s*children (?:under (\d+)|(\d+) and under) enter free[.](?=\s|$)/#),
              let limit = Int(entry.1 ?? entry.2 ?? ""),
              entry.1 == nil ? age > limit : age >= limit else { return nil }
        let map = source.firstMatch(of: #/(?i)(?:^|[.!?\n])\s*visitors aged (?:under (\d+)|(\d+) and under) receive a free (?:pocket )?map[.](?=\s|$)/#)
        // 只在来源能完整解释这项请求时给出结论，其他条件保留原答与原文对照。
        if question.contains(#/(?i)\bmap\b|地图|地圖/#) && map == nil { return nil }
        let trim = CharacterSet.whitespacesAndNewlines.union(.punctuationCharacters)
        let entrySentence = String(entry.0).trimmingCharacters(in: trim)
        let mapSentence = map.map { String($0.0).trimmingCharacters(in: trim) }
        // 日期、会员或通票等免票条件不一定出现年龄或价格。只在已识别条款覆盖全文时改写回答。
        var remainder = source
        for clause in [String(adult.0), entrySentence, mapSentence].compactMap({ $0 }) {
            guard let range = remainder.range(of: clause) else { return nil }
            remainder.replaceSubrange(range, with: " ")
        }
        guard remainder.allSatisfy({ $0.isWhitespace || $0 == "." }) else { return nil }
        let eligible = map.flatMap { rule -> Bool? in
            guard let threshold = Int(rule.1 ?? rule.2 ?? "") else { return nil }
            return rule.1 == nil ? age <= threshold : age < threshold
        }
        return Self(age: age, adultPrice: String(adult.0),
                    entrySentence: entrySentence, mapSentence: mapSentence, canCollectMap: eligible)
    }

    private func matchesAdultPrice(_ price: Substring) -> Bool {
        let literal = #/([$€£¥])\s*(\d+(?:[.,]\d+)?)/#
        guard let adult = adultPrice.firstMatch(of: literal) else { return false }
        if let claim = price.wholeMatch(of: literal) {
            return claim.1 == adult.1 && claim.2 == adult.2
        }
        guard let claim = price.wholeMatch(of: #/(\d+(?:[.,]\d+)?)\s*(美元|[欧歐]元|英[镑鎊])/#),
              claim.1 == adult.2 else { return false }
        let currency = ["美元": "$", "欧元": "€", "歐元": "€", "英镑": "£", "英鎊": "£"]
        return currency[String(claim.2)] == String(adult.1)
    }

    func unverifiedPrice(in answer: String) -> Bool {
        // 只有单独的应付结论才从单人问题继承主语。单说“票价为…”不能确定付款人。
        let purchase = #/(?:需要?|要)[购購买買]票[，,]\s*票[价價][为為是]?\s*(.+?)/#
        let reply = answer.trimmingCharacters(in: .whitespacesAndNewlines.union(CharacterSet(charactersIn: "。")))
        if let due = reply.wholeMatch(of: #/(?:需付|[应應]付|需要支付)\s*(.+)/#) { return matchesAdultPrice(due.1) }
        if let direct = reply.wholeMatch(of: purchase) { return matchesAdultPrice(direct.1) }

        // 其余结论需要明确的儿童主语。保留疑问、假设、成人说明及金额或年龄不符的原答。
        return reply.components(separatedBy: CharacterSet(charactersIn: "。！；\n;")).contains { sentence in
            let text = sentence.trimmingCharacters(in: .whitespacesAndNewlines)
            if let claim = text.wholeMatch(of: #/
                (?i) (?:(?:a|the|your)\s)? (?:child|([0-9]{1,2})[-\s]year[-\s]old(?:\schild)?)
                \s(?:pays|must\spay|is\scharged)\s (.+?) [.]?
                /#) {
                if let years = claim.1, Int(years) != age { return false }
                return claim.2.wholeMatch(of: #/(?i)(?:the )?adult (?:fare|price)/#) != nil || matchesAdultPrice(claim.2)
            }

            guard let subject = text.prefixMatch(of: #/
                (?:([0-9]{1,2})\s*[周週]?[岁歲](?:的?(?:孩子|小孩|儿童|兒童))?|(?:[这這][个個])?(?:孩子|小孩|儿童|兒童))\s*
                /#) else { return false }
            if let years = subject.1, Int(years) != age { return false }
            let action = text[subject.range.upperBound...]
            if action.wholeMatch(of: #/(?:需要?|要)?(?:按成人票?[价價](?:支付)?|[买買]成人票)/#) != nil { return true }
            if let paid = action.wholeMatch(of: #/(?:需付|[应應]付|(?:需要?|要)?支付|的?票[价價][为為是])\s*(.+)/#) {
                return matchesAdultPrice(paid.1)
            }
            if let paid = action.wholeMatch(of: purchase) { return matchesAdultPrice(paid.1) }
            // 引用来源只证明成人价。须同时断言这个孩子要购票，且明确套用所引金额。
            guard let quoted = action.wholeMatch(of: #/
                不属于“未满\d+岁”，所以(?:需要?|要)[买购]票，票价为“([^”]+)[.]”中的([^（]+)(?:（[^（）]+）)?
                /#), quoted.1.lowercased() == adultPrice.lowercased() else { return false }
            return matchesAdultPrice(quoted.2)
        }
    }

    var summary: String {
        var parts = [interfaceText("\(age) 岁不符合免票条件。")]
        if let canCollectMap { parts.append(canCollectMap ? interfaceText("可以领取免费地图。") : interfaceText("不符合免费地图领取条件。")) }
        parts.append(interfaceText("该年龄票价未说明。"))
        return parts.joined(separator: " ")
    }

    var evidence: String {
        ([adultPrice, entrySentence, mapSentence].compactMap { $0 }).joined(separator: "\n")
    }
}

/// 在发送确认与提交之间，服务地址、模型和凭据都必须仍然一致。
struct ModelSendDestination {
    let configuration: ModelConfiguration
    private let credentialDigest: SHA256.Digest

    init(_ configuration: ModelConfiguration) {
        self.configuration = configuration
        credentialDigest = SHA256.hash(data: Data(ModelCredentialStore.read(for: configuration).utf8))
    }

    func approvedKey(for current: ModelConfiguration) throws -> String {
        guard current == configuration else { throw PageSnapshotError.changed }
        let key = ModelCredentialStore.read(for: current)
        guard SHA256.hash(data: Data(key.utf8)) == credentialDigest else { throw PageSnapshotError.changed }
        return key
    }
}

/// One sheet's selection, document consent and asynchronous operation. No state
/// survives a revoked window lifetime, even if an injected service ignores cancel.
@MainActor
final class PageAssistantModel: ObservableObject {
    typealias ReadPage = @MainActor (BrowserTab, Bool) async throws -> PageSnapshot
    typealias Stream = @MainActor (ModelConfiguration, String, String, [String], String,
                                  @escaping @MainActor @Sendable (String) -> Void) async throws -> String
    struct SourceIdentity: Equatable {
        let tabID: UUID
        let instanceID: UUID
        let epoch: UInt64
        let webViewGeneration: UInt64
        let url: URL
        @MainActor init?(_ tab: BrowserTab) {
            guard !tab.isDisposed, let url = tab.url else { return nil }
            tabID = tab.id; instanceID = tab.instanceID; epoch = tab.navigationEpoch
            webViewGeneration = tab.webViewGeneration; self.url = url
        }
        @MainActor func matches(_ tab: BrowserTab) -> Bool { Self(tab) == self && !tab.isLoading }
    }
    struct Consent {
        let configuration: ModelConfiguration
        let goal: String
        let sources: [PageSnapshot]
        let identities: [SourceIdentity]
        let profile: BrowserProfile
        let privateSessionID: UUID
        let lifetime: UUID
        let credentialDigest: String
        let previewLanguage = AegisLocalization.current
        var sourceTexts: [String] {
            sources.enumerated().map { AegisLocalization.additional("来源 [\($0.offset + 1)]：\($0.element.title)\n\($0.element.text)", snapshot: previewLanguage) }
        }
        var preview: String { PIIScanner.scan(([goal] + sourceTexts).joined(separator: "\n\n")).redacted }
    }

    @Published private(set) var selected: Set<UUID> = []
    @Published var goal = ""
    @Published private(set) var skipped: [UUID: String] = [:]
    @Published private(set) var previousDraft: String?
    private var generatedDraft: String?
    private var draftAfterTemplate: String?
    var canUndoTemplate: Bool { previousDraft != nil && draftAfterTemplate == goal }
    static let sourceLimit = 5

    var hasCustomDraft: Bool {
        !goal.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty && goal != generatedDraft
    }
    // 只有本次已读完、仍绑定原页面的资料才处于待确认。发送前不落盘，也不创建历史记录。
    var awaitingConfirmation: Bool {
        !busy && error == nil && !snapshots.isEmpty && output.isEmpty && (status == "等待确认发送" || status == Self.draftStatus)
            && sourcesMatch(identities) && lifetime.isCurrent(lifetime.generation)
    }

    var resolvedGoal: String {
        if !snapshots.isEmpty, goal.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            return AegisLocalization.string("总结主要内容，并给出来源引用。")
        }
        return goal
    }
    func applyTemplate(_ text: String, replacing: Bool = false) {
        guard !busy else { return }
        consent = nil
        let append = hasCustomDraft && !replacing
        previousDraft = goal
        goal = append ? goal + "\n" + text : text
        generatedDraft = append ? nil : text
        draftAfterTemplate = goal
    }
    func undoTemplate() {
        guard !busy, canUndoTemplate, let previousDraft else { return }
        consent = nil
        goal = previousDraft
        self.previousDraft = nil
        draftAfterTemplate = nil
        generatedDraft = nil
    }
    static func supports(_ tab: BrowserTab) -> Bool {
        guard !tab.isDisposed, tab.protectionIncident == nil, let url = tab.requestedURL ?? tab.url, url.host != nil else { return false }
        return ["http", "https"].contains(url.scheme?.lowercased() ?? "")
    }

    @Published private(set) var snapshots: [PageSnapshot] = []
    @Published private(set) var output = ""
    @Published private(set) var outputComplete = false
    @Published var status: LocalizedStringResource = "准备中"
    @Published var error: (any Error)?
    @Published private(set) var busy = false
    @Published private(set) var consent: Consent?
    @Published private(set) var taskID: UUID?
    private(set) var resultGoal = ""
    // 仅供继续提问时在屏幕上对照，不加入下一次授权或请求。
    @Published private(set) var previousAnswer = ""
    @Published private(set) var priceWarning: AdmissionEvidence?
    var displayAnswer: String { priceWarning?.summary ?? output }

    static let draftStatus = LocalizedStringResource("草稿 · 未发送", table: "Interface")
    let lifetime: AssistantOperationLifetime
    private weak var browser: BrowserSession?
    private weak var settings: BrowserSettings?
    private weak var tasks: AssistantTaskStore?
    private let readPage: ReadPage
    private let stream: Stream
    private let credential: @MainActor (ModelConfiguration) -> String
    private var generation = UUID()
    private var streamingGeneration: UUID?
    private var identities: [SourceIdentity] = []
    private var environmentObservers: Set<AnyCancellable> = []
    private var documentObservers: Set<AnyCancellable> = []

    init(lifetime: AssistantOperationLifetime = AssistantOperationLifetime(),
         credential: @escaping @MainActor (ModelConfiguration) -> String = { ModelCredentialStore.read(for: $0) },
         readPage: @escaping ReadPage = { try await $0.snapshot(privateReadConfirmed: $1) },
         stream: @escaping Stream = { configuration, key, goal, sources, language, onText in
             try await ModelClient(configuration: configuration, key: key).streamComplete(
                 goal: goal, sources: sources, language: language, onText: onText)
         }) {
        self.lifetime = lifetime; self.credential = credential; self.readPage = readPage; self.stream = stream
        lifetime.sceneDeactivated.sink { [weak self] in self?.revoke(clearSources: true) }.store(in: &environmentObservers)
        NotificationCenter.default.publisher(for: UIApplication.willResignActiveNotification)
            .sink { [weak self] _ in self?.revoke(clearSources: true) }.store(in: &environmentObservers)
    }

    func attach(browser: BrowserSession, settings: BrowserSettings, tasks: AssistantTaskStore) {
        guard self.browser !== browser else { return }
        revoke(clearSources: true)
        self.browser = browser; self.settings = settings; self.tasks = tasks
        selected = []
        if let tab = browser.activeTab, Self.supports(tab) { selected.insert(tab.id) }
        browser.$profile.dropFirst().sink { [weak self] _ in self?.revoke(clearSources: true) }.store(in: &environmentObservers)
        browser.$standardTabs.dropFirst().sink { [weak self] tabs in self?.tabsChanged(tabs, profile: .standard) }.store(in: &environmentObservers)
        browser.$privateTabs.dropFirst().sink { [weak self] tabs in self?.tabsChanged(tabs, profile: .privateMode) }.store(in: &environmentObservers)
        settings.$model.dropFirst().sink { [weak self] _ in self?.revoke(clearSources: true) }.store(in: &environmentObservers)
    }

    private func tabsChanged(_ tabs: [BrowserTab], profile: BrowserProfile) {
        guard let browser, browser.profile == profile else { return }
        let live = Set(tabs.filter { !$0.isDisposed }.map(\.id))
        if browser.isWindowClosed || !selected.isSubset(of: live) { revoke(clearSources: true) }
        selected.formIntersection(live)
    }

    func select(_ id: UUID, included: Bool) {
        guard !busy, selected.contains(id) != included else { return }
        if included {
            guard selected.count < Self.sourceLimit, let tab = browser?.visibleTabs.first(where: { $0.id == id }),
                  Self.supports(tab) else { return }
        }
        revoke(clearSources: true)
        if included { selected.insert(id) } else { selected.remove(id) }
    }

    func removePendingSources() {
        guard awaitingConfirmation else { return }
        clearSelection()
    }

    func clearSelection() {
        guard !busy, !selected.isEmpty else { return }
        revoke(clearSources: true)
        selected = []
    }

    func restore(_ record: AssistantTaskRecord) {
        guard let browser, record.visible(inPrivateMode: browser.profile.isPrivate) else { return }
        revoke(clearSources: true); goal = record.goal; selected = []
        previousDraft = nil
        generatedDraft = nil
        for url in record.sources.prefix(Self.sourceLimit) where ["http", "https"].contains(url.scheme ?? "") {
            if let tab = browser.visibleTabs.first(where: { $0.url == url }) { selected.insert(tab.id) }
            else if browser.visibleTabs.count < 50 { let tab = browser.newTab(); tab.load(url); selected.insert(tab.id) }
        }
        status = "任务已恢复，请重新读取页面并确认发送。"
    }

    private func active(_ token: UUID, profile: BrowserProfile, lifetimeToken: UUID) -> Bool {
        guard generation == token, lifetime.isCurrent(lifetimeToken), !Task.isCancelled,
              let browser, !browser.isWindowClosed, browser.profile == profile, browser.agentIsAvailable else { return false }
        return true
    }

    private func sourcesMatch(_ values: [SourceIdentity]) -> Bool {
        guard let browser, !browser.isWindowClosed else { return false }
        if values.isEmpty { return selected.isEmpty && snapshots.isEmpty && skipped.isEmpty }
        return values.allSatisfy { identity in
            browser.visibleTabs.contains { identity.matches($0) }
        }
    }

    private func observeDocuments(_ values: [SourceIdentity]) {
        documentObservers.removeAll()
        guard let browser else { return }
        for identity in values {
            guard let tab = browser.visibleTabs.first(where: { $0.id == identity.tabID }) else { continue }
            tab.$navigationEpoch.dropFirst().sink { [weak self] epoch in
                if epoch != identity.epoch { self?.revoke(clearSources: true) }
            }.store(in: &documentObservers)
            tab.$url.dropFirst().sink { [weak self] url in
                if url != identity.url { self?.revoke(clearSources: true) }
            }.store(in: &documentObservers)
        }
    }

    func beginQuestion(keepingSources: Bool) {
        guard outputComplete, !busy else { return }
        let answer = displayAnswer
        let sourceIDs = Set(snapshots.map(\.id))
        revoke(clearSources: true)
        selected = keepingSources ? sourceIDs : []
        previousAnswer = keepingSources ? answer : ""
        goal = ""
        previousDraft = nil
        generatedDraft = nil
        draftAfterTemplate = nil
    }

    func readPages(thenPreview: Bool = false) {
        guard let browser, !browser.isWindowClosed else { return }
        revoke(clearSources: true)
        let profile = browser.profile, lifetimeToken = lifetime.generation, token = generation
        guard active(token, profile: profile, lifetimeToken: lifetimeToken) else { return }
        let tabs = browser.visibleTabs.filter { selected.contains($0.id) }
        guard !tabs.isEmpty, tabs.count <= Self.sourceLimit else { return }
        error = nil; busy = true; status = "正在读取页面"
        browser.protectAssistantTabs(Set(tabs.map(\.id)))
        lifetime.operation = Task { @MainActor [weak self] in
            guard let self else { return }
            do {
                var values: [PageSnapshot] = [], captured: [SourceIdentity] = []
                for tab in tabs {
                    guard active(token, profile: profile, lifetimeToken: lifetimeToken), !tab.isDisposed,
                          browser.visibleTabs.contains(where: { $0 === tab }) else { throw PageSnapshotError.changed }
                    let source: PageSnapshot
                    do {
                        source = try await readPage(tab, profile.isPrivate)
                    } catch let reason as PageSnapshotError {
                        guard active(token, profile: profile, lifetimeToken: lifetimeToken) else { throw reason }
                        // 导航失效仍撤销整次授权，仅跳过单独不可读取的页面。
                        if case .changed = reason { throw reason }
                        skipped[tab.id] = reason.localizedDescription
                        if tabs.count == 1 { throw reason }
                        continue
                    }
                    guard active(token, profile: profile, lifetimeToken: lifetimeToken),
                          let identity = SourceIdentity(tab), identity.matches(tab),
                          source.id == identity.tabID, source.url == identity.url, source.navigationEpoch == identity.epoch else { throw PageSnapshotError.changed }
                    values.append(source); captured.append(identity)
                    // A captured source can change while the next read ignores cancellation.
                    observeDocuments(captured)
                }
                guard !captured.isEmpty else { throw PageSnapshotError.unavailable }
                guard active(token, profile: profile, lifetimeToken: lifetimeToken), sourcesMatch(captured) else {
                    revokeIfCurrent(token)
                    return
                }
                snapshots = values; identities = captured; busy = false; status = Self.draftStatus
                lifetime.operation = nil
                observeDocuments(captured)
                if thenPreview { requestConsent() }
            } catch {
                guard active(token, profile: profile, lifetimeToken: lifetimeToken) else {
                    revokeIfCurrent(token)
                    return
                }
                documentObservers.removeAll()
                self.error = error; busy = false; status = "读取失败"; lifetime.operation = nil
                browser.protectAssistantTabs([])
            }
        }
    }

    func requestConsent() {
        guard let browser, let settings, !busy, sourcesMatch(identities), lifetime.isCurrent(lifetime.generation) else {
            error = PageSnapshotError.changed; return
        }
        guard !resolvedGoal.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else { return }
        let proposal = Consent(configuration: settings.model, goal: resolvedGoal, sources: snapshots, identities: identities,
                          profile: browser.profile, privateSessionID: browser.privateSessionID,
                          lifetime: lifetime.generation, credentialDigest: digest(credential(settings.model)))
        let text = ([proposal.goal] + proposal.sourceTexts).joined(separator: "\n\n")
        guard text.utf8.count <= 180_000 else { error = ModelClientError.tooLarge; return }
        guard !PIIScanner.scan(text).matches.contains(where: { $0.kind == .secret }) else {
            error = ModelClientError.sensitiveData
            return
        }
        error = nil
        status = "等待确认发送"
        consent = proposal
    }
    func dismissConsent() {
        guard consent != nil else { return }
        consent = nil
        status = Self.draftStatus
    }

    private func valid(_ consent: Consent) -> Bool {
        guard let browser, let settings, !browser.isWindowClosed, browser.profile == consent.profile,
              browser.privateSessionID == consent.privateSessionID, browser.agentIsAvailable,
              resolvedGoal == consent.goal, settings.model == consent.configuration, lifetime.isCurrent(consent.lifetime),
              digest(credential(consent.configuration)) == consent.credentialDigest else { return false }
        return sourcesMatch(consent.identities)
    }
    private func revokeIfCurrent(_ token: UUID) {
        if generation == token { revoke(clearSources: true) }
    }
    private func digest(_ key: String) -> String { SHA256.hash(data: Data(key.utf8)).map { String(format: "%02x", $0) }.joined() }

    private func sealStream(_ token: UUID) {
        if streamingGeneration == token { streamingGeneration = nil }
    }

    func send() {
        guard let approved = consent else { return }
        consent = nil
        guard valid(approved), let browser, let tasks else { error = PageSnapshotError.changed; return }
        generation = UUID()
        let token = generation
        let key = credential(approved.configuration)
        taskID = nil // A new operation must never interrupt a prior completed record.
        busy = true; error = nil; output = ""; outputComplete = false; status = "正在连接模型服务"
        previousAnswer = ""
        resultGoal = approved.goal
        priceWarning = nil
        let admission = approved.sources.count == 1 && !approved.sources[0].truncated
            ? AdmissionEvidence.read(source: approved.sources[0].text, question: approved.goal) : nil
        lifetime.operation = Task { @MainActor [weak self] in
            guard let self else { return }
            // Consent can be revoked between the confirm tap and the task's first turn.
            guard active(token, profile: approved.profile, lifetimeToken: approved.lifetime), valid(approved) else { revokeIfCurrent(token); return }
            do {
                taskID = nil
                // 历史记录仅接收与预览一致的脱敏问题，凭据仍在授权前直接拦截。
                if !approved.profile.isPrivate {
                    taskID = try tasks.begin(goal: PIIScanner.scan(approved.goal).redacted, sources: approved.sources.map(\.url))
                }
                let recordID = taskID
                let sourceTexts = approved.sourceTexts
                guard active(token, profile: approved.profile, lifetimeToken: approved.lifetime), valid(approved) else { revokeIfCurrent(token); return }
                streamingGeneration = token
                let text = try await stream(approved.configuration, key, approved.goal, sourceTexts, AegisLocalization.current.dialect) { [weak self] partial in
                    guard let self, self.streamingGeneration == token,
                          self.active(token, profile: approved.profile, lifetimeToken: approved.lifetime), self.valid(approved) else { return }
                    // 核对票价前不将未经证实的金额作为流式结论先展示。
                    if admission == nil { self.output = partial }
                    self.status = "正在生成回答"
                }
                // Seal before publishing or persisting a terminal state. Generation
                // validity alone also permits a completed result to remain saveable.
                sealStream(token)
                guard active(token, profile: approved.profile, lifetimeToken: approved.lifetime), valid(approved) else { revokeIfCurrent(token); return }
                if let recordID { try tasks.finish(recordID, state: .completed) }
                if let admission, admission.unverifiedPrice(in: text) { priceWarning = admission }
                output = text; outputComplete = true; busy = false; status = "已完成"; lifetime.operation = nil
            } catch {
                sealStream(token)
                guard active(token, profile: approved.profile, lifetimeToken: approved.lifetime), valid(approved) else { revokeIfCurrent(token); return }
                if let taskID { try? tasks.finish(taskID, state: .failed) }
                if let failure = error as? ModelClientError, [.invalidCitation, .invalidResponse, .sensitiveData].contains(failure) { output = "" }
                self.error = error; busy = false; status = "分析失败"; lifetime.operation = nil
            }
            browser.protectAssistantTabs([])
        }
    }

    func cancel() { revoke(clearSources: false) }
    func revoke(clearSources: Bool) {
        generation = UUID() // Revoke before cancelling an uncooperative dependency.
        streamingGeneration = nil
        lifetime.invalidate()
        if busy, let taskID, let tasks { try? tasks.finish(taskID, state: .interrupted) }
        lifetime.operation = nil; consent = nil; taskID = nil
        browser?.protectAssistantTabs([])
        let wasBusy = busy
        if busy { outputComplete = false; status = "已暂停，可重新运行" }
        busy = false
        if clearSources {
            priceWarning = nil; previousAnswer = ""; resultGoal = ""
            skipped = [:]; snapshots = []; identities = []; output = ""; outputComplete = false; error = nil
            documentObservers.removeAll()
            if !wasBusy { status = "准备中" }
        }
    }

    var report: String {
        let answer = priceWarning.map {
            [$0.summary, $0.evidence, interfaceText("原文未证实"), interfaceText("模型原答"), output].joined(separator: "\n\n")
        } ?? output
        return answer + "\n\n" + snapshots.enumerated().map { "[\($0.offset + 1)] \($0.element.title)\n\($0.element.url.absoluteString)\n\($0.element.capturedAt.formatted())" }.joined(separator: "\n\n")
    }
    func saveResult() {
        guard outputComplete, sourcesMatch(identities), let browser, let tasks else { return }
        do {
            if let taskID { try tasks.saveReport(report, for: taskID) }
            else if browser.profile.isPrivate {
                taskID = try tasks.saveCompletedReport(goal: PIIScanner.scan(resultGoal).redacted,
                                                       sources: snapshots.map(\.url), report: report)
            }
            else { return }
            status = "研究结果已加密保存。"
        } catch { self.error = error }
    }
}
