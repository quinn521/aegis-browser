import BrowserKit
import SwiftUI

/// One presentation owner per browser window. Requests arriving during dismissal
/// are handed off only after the retiring presentation acknowledges its own ID.
@MainActor
final class BrowserPresentationCoordinator: ObservableObject {
    enum Route {
        case tabs, assistant, library, settings, reading, windows, webApplications
        case readPage(ReadingDraft), translationLimit(ReadingDraft), pageTranslation(PageTranslationPreview), readingTranslation(ReadingDraft), assistantTranslation
        case website(WebsiteDestination)
        case find(UUID, UUID)
        case downloads(URL?, BrowserAccessDownload?)
        case filePreview(FilePreviewItem)
        case markdown(MarkdownDocument)
        case external(URL)
        case privateBookmark(UUID, URL, UInt64)
        case windowError(AegisLocalizedMessage)
        case inputError(AegisLocalizedMessage)
        case pageShare(BrowserPageShare)
        case webpageCapture(WebpageCaptureItem)
        case captureError(String)

        var isAlert: Bool {
            switch self { case .external, .privateBookmark, .windowError, .captureError, .inputError: true; default: false }
        }
        var isExternal: Bool { if case .external = self { true } else { false } }
        var isPageCaptureOrShare: Bool {
            switch self { case .pageShare, .webpageCapture, .captureError, .readPage, .translationLimit, .pageTranslation, .readingTranslation, .assistantTranslation: true; default: false }
        }
        var isDocumentBound: Bool {
            switch self { case .assistant, .find: true; default: isPageCaptureOrShare }
        }
        var isProfileBound: Bool {
            switch self { case .assistant, .library, .downloads, .find, .website, .filePreview, .markdown, .reading, .webApplications, .privateBookmark: true; default: isPageCaptureOrShare }
        }
    }
    struct Request: Identifiable {
        let id: UUID
        let route: Route
        let scope: UUID?
    }
    @Published private(set) var current: Request?
    @Published private(set) var isDismissing = false
    @Published var sitePanelOpen = false
    private enum Resolution { case waiting, resolved(Route?) }
    private struct Slot {
        let id: UUID
        let scope: UUID?
        var result: Resolution = .waiting
    }
    private var queue: [Slot] = []
    var pending: [Request] {
        queue.compactMap { slot in
            guard case let .resolved(route?) = slot.result else { return nil }
            return Request(id: slot.id, route: route, scope: slot.scope)
        }
    }
    private var shownID: UUID?
    private var shownReaderID: UUID?
    var blocksBrowserCommands: Bool { sitePanelOpen || current != nil || !queue.isEmpty }

    func request(_ route: Route) {
        resolve(reserve(), to: route)
    }

    func reserve(scope: UUID? = nil) -> UUID {
        let id = UUID()
        objectWillChange.send()
        queue.append(Slot(id: id, scope: scope))
        return id
    }

    func resolve(_ id: UUID, to route: Route?) {
        guard let index = queue.firstIndex(where: { $0.id == id }), case .waiting = queue[index].result else { return }
        objectWillChange.send()
        queue[index].result = .resolved(route)
        advance()
    }

    func revoke(scope: UUID) {
        objectWillChange.send()
        queue.removeAll { $0.scope == scope }
        if let current, current.scope == scope { dismiss(current.id) }
        advance()
    }

    private func advance() {
        guard current == nil else { return }
        while let first = queue.first, case let .resolved(result) = first.result {
            queue.removeFirst()
            if let result {
                if sitePanelOpen { sitePanelOpen = false }
                current = Request(id: first.id, route: result, scope: first.scope)
                return
            }
        }
    }

    func didPresent(_ id: UUID, readingOverflow: Bool = false) {
        guard let current, current.id == id, !isDismissing else { return }
        shownID = id
        switch current.route {
        case .readPage, .readingTranslation: shownReaderID = id
        // 超长网页先显示提示，只有切到编辑器后才可能有草稿。
        case .translationLimit where readingOverflow: shownReaderID = id
        default: break
        }
    }

    func dismiss(_ id: UUID) {
        guard current?.id == id else { return }
        isDismissing = true
        if shownID != id { didDismiss(id) }
    }

    func didDismiss(_ id: UUID) {
        guard current?.id == id, isDismissing else { return }
        current = nil
        shownID = nil
        shownReaderID = nil
        isDismissing = false
        advance()
    }

    func closeWindow() {
        sitePanelOpen = false
        queue.removeAll(); current = nil; shownID = nil; shownReaderID = nil; isDismissing = false
    }

    func activeTabDidChange() {
        // 脚本也能激活新标签。标签切换撤销旧页操作，但不能绕过已显示草稿的放弃确认。
        invalidate(except: shownReaderID) { route in
            if case .find = route { return true }
            return route.isPageCaptureOrShare
        }
    }

    func pageDidNavigate() {
        // 保留表单身份，网页授权仍由编辑器按原文档撤销。排队和未展示的内容一律撤销。
        invalidate(except: shownReaderID, where: \.isPageCaptureOrShare)
    }

    func scenePhaseChanged(_ phase: ScenePhase) {
        guard phase != .active else { return }
        invalidate(except: shownReaderID) { route in
            // 系统语言包确认可能暂时让窗口失去焦点，由翻译面板区分下载和外发。
            if phase == .inactive, case .pageTranslation = route { return false }
            return route.isDocumentBound
        }
    }

    func invalidate(except retainedID: UUID? = nil, where predicate: (Route) -> Bool) {
        objectWillChange.send()
        queue.removeAll { slot in
            guard case let .resolved(route?) = slot.result else { return false }
            return predicate(route)
        }
        if let current, current.id != retainedID, predicate(current.route) { dismiss(current.id) }
        advance()
    }
}
