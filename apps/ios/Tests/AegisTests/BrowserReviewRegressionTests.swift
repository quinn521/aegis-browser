import Combine
import JavaScriptCore
import Network
import Synchronization
import UIKit
import WebKit
import XCTest
@testable import Aegis
@testable import BrowserKit

@MainActor
final class BrowserPreferenceMergeTests: XCTestCase {
    func testStaleWindowDraftSavesOnlyEditedFieldsInPersistedRepresentation() throws {
        let suite = "aegis-preference-merge-" + UUID().uuidString
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suite))
        defer { defaults.removePersistentDomain(forName: suite) }
        let preferences = BrowserPreferences(defaults: defaults)
        let firstBaseline = preferences.values, secondBaseline = preferences.values
        var first = firstBaseline, second = secondBaseline
        first.zoom = 1.25
        second.desktop = true; second.saveHistory = false
        try preferences.saveChanges(second, since: secondBaseline)
        let siteURL = URL(string: "http://127.0.0.1:8768/fixture")!
        var permission = SitePreferences(); permission.camera = .deny; permission.microphone = .deny
        try preferences.setSite(permission, for: siteURL)
        var protection = preferences.values; protection.linkSanitization = false
        try preferences.save(protection)
        try preferences.saveChanges(first, since: firstBaseline)
        let reopened = BrowserPreferences(defaults: defaults)
        XCTAssertEqual(reopened.values.zoom, 1.25)
        XCTAssertTrue(reopened.values.desktop)
        XCTAssertFalse(reopened.values.saveHistory)
        XCTAssertFalse(reopened.values.linkSanitization)
        XCTAssertEqual(reopened.site(for: siteURL).camera, .deny)
        XCTAssertEqual(reopened.site(for: siteURL).microphone, .deny)
        let bytes = try XCTUnwrap(defaults.data(forKey: "browser.preferences.v1"))
        let stored = try XCTUnwrap(JSONSerialization.jsonObject(with: bytes) as? [String: Any])
        XCTAssertEqual(stored["zoom"] as? Double, 1.25)
        XCTAssertEqual(stored["desktop"] as? Bool, true)
        let sites = try XCTUnwrap(stored["sites"] as? [String: [String: Any]])
        XCTAssertEqual(sites["http://127.0.0.1:8768"]?["camera"] as? String, "deny")
    }

    func testConcurrentSiteDraftsMergeFieldsAndInvalidSaveRollsBackBytesAndPublishedState() throws {
        let suite = "aegis-preference-rollback-" + UUID().uuidString
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suite))
        defer { defaults.removePersistentDomain(forName: suite) }
        let preferences = BrowserPreferences(defaults: defaults)
        let url = URL(string: "http://localhost:8768/fixture")!
        let siteBaseline = preferences.site(for: url)
        var zoom = siteBaseline; zoom.zoom = 1.5
        var permission = siteBaseline; permission.camera = .deny
        try preferences.saveSiteChanges(permission, since: siteBaseline, for: url)
        try preferences.saveSiteChanges(zoom, since: siteBaseline, for: url)
        XCTAssertEqual(preferences.site(for: url).camera, .deny)
        XCTAssertEqual(BrowserPreferences(defaults: defaults).site(for: url).zoom, 1.5)

        let baseline = preferences.values
        var invalid = baseline; invalid.searchEngine = .custom; invalid.customSearch = "http://localhost/?q={searchTerms}"
        var concurrent = preferences.values; concurrent.requireMediaGesture = false
        try preferences.save(concurrent)
        let before = preferences.values, bytes = defaults.data(forKey: "browser.preferences.v1")
        XCTAssertThrowsError(try preferences.saveChanges(invalid, since: baseline))
        XCTAssertEqual(preferences.values, before)
        XCTAssertEqual(defaults.data(forKey: "browser.preferences.v1"), bytes)
        XCTAssertEqual(BrowserPreferences(defaults: defaults).values, before)
        var invalidSite = zoom; invalidSite.desktop = true
        XCTAssertThrowsError(try preferences.saveSiteChanges(invalidSite, since: zoom, for: URL(string: "file:///synthetic")!))
        XCTAssertEqual(defaults.data(forKey: "browser.preferences.v1"), bytes)
    }
}

@MainActor
final class SiteEnvironmentDateTests: XCTestCase {
    func testSiteDefaultsPreserveNativeLocaleFormattingAndOptionAccess() throws {
        for zone in ["", "America/New_York"] {
            let context = try XCTUnwrap(JSContext())
            let environment = SiteEnvironment(language: "fr", timeZone: zone)
            assertScript(context, """
            globalThis.location = {origin: "https://example.test"};
            globalThis.Navigator = function Navigator() {};
            const date = new Date("2026-07-01T01:02:03.456Z");
            const methods = ["toLocaleString", "toLocaleDateString", "toLocaleTimeString"];
            const outcome = (call) => {
              try { return call(); } catch (error) { return error.name; }
            };
            const snapshot = (locale, zone) => {
              const reads = [];
              const inherited = Object.create({
                get weekday() { reads.push("weekday"); return "long"; },
                get timeZone() { reads.push("timeZone"); return "UTC"; }
              });
              Object.defineProperty(inherited, "unused", {
                enumerable: true, get() { throw new Error("unrelated getter"); }
              });
              Object.freeze(inherited);
              const frozen = Object.freeze({fractionalSecondDigits: 3, timeZone: zone});
              const poison = {get timeZone() { throw new Error("early option read"); }};
              const defaults = zone === undefined ? undefined : {timeZone: zone};
              return {
                weekday: date.toLocaleDateString("en-US", {weekday: "long", timeZone: "UTC"}),
                defaults: methods.map(method => date[method](locale, defaults)),
                fraction: date.toLocaleTimeString(locale, frozen),
                inherited: date.toLocaleDateString(locale, inherited),
                intl: new Intl.DateTimeFormat(locale, inherited).format(date),
                intlDefaults: new Intl.DateTimeFormat(locale, defaults).format(date),
                reads,
                invalidZone: outcome(() => date.toLocaleString(locale, {timeZone: ""})),
                invalidIntlZone: outcome(() => new Intl.DateTimeFormat(locale, {timeZone: ""})),
                invalidDates: methods.map(method => new Date(NaN)[method](undefined, poison)),
                invalidReceivers: methods.map(method =>
                  outcome(() => Date.prototype[method].call({}, undefined, poison)))
              };
            };
            const expected = snapshot("fr", "\(zone)" || undefined);
            \(environment.pageScript(origin: "https://example.test"))
            const actual = snapshot(undefined, undefined);
            for (const key of Object.keys(expected)) {
              if (JSON.stringify(actual[key]) !== JSON.stringify(expected[key])) {
                throw new Error(key + " changed with site zone '\(zone)'");
              }
            }
            true;
            """)
        }
    }

    func testLegacyInvalidLanguageKeepsNativeLocaleAndSiteTimeZone() throws {
        let context = try XCTUnwrap(JSContext())
        let environment = SiteEnvironment(language: "de-1996-1996", timeZone: "America/New_York")
        assertScript(context, """
        globalThis.location = {origin: "https://example.test"};
        globalThis.Navigator = function Navigator() {};
        Navigator.prototype.language = "fr-CA";
        const nativeLocale = new Intl.DateTimeFormat().resolvedOptions().locale;
        const date = new Date("2026-07-01T01:02:03Z");
        \(environment.pageScript(origin: "https://example.test"))
        const options = new Intl.DateTimeFormat().resolvedOptions();
        new Navigator().language === "fr-CA" && options.locale === nativeLocale &&
          options.timeZone === "America/New_York" && date.getHours() === 21 &&
          ["toLocaleString", "toLocaleDateString", "toLocaleTimeString"].every(method =>
            date[method]() === date[method](nativeLocale));
        """)
    }

    func testInvalidDatesAndReceiversMatchNativeMethods() throws {
        let context = try contextWithSiteTimeZone(prelude: """
        const getters = ["getFullYear", "getMonth", "getDate", "getDay", "getHours", "getMinutes",
                         "getSeconds", "getTimezoneOffset"];
        const formatters = ["toString", "toLocaleString", "toLocaleDateString", "toLocaleTimeString"];
        const invalid = new Date(NaN);
        const args = ["invalid locale", { get timeZone() { throw new Error("read options"); } }];
        const nativeStrings = formatters.map((method) => invalid[method](...args));
        """)
        assertScript(context, """
        for (const method of getters) {
          if (!Number.isNaN(invalid[method]())) throw new Error(method + " must return NaN");
        }
        for (const [index, method] of formatters.entries()) {
          if (invalid[method](...args) !== nativeStrings[index]) throw new Error(method + " changed invalid text");
        }
        for (const method of [...getters, ...formatters]) {
          for (const receiver of [null, 0, { valueOf: () => 0 }]) {
            try {
              Date.prototype[method].call(receiver, ...args);
            } catch (error) {
              if (error instanceof TypeError) continue;
              throw error;
            }
            throw new Error(method + " accepted a non-Date receiver");
          }
        }
        true;
        """)
    }

    func testValidDatesUseSiteZoneAndPreserveExplicitTimeZone() throws {
        let context = try contextWithSiteTimeZone(prelude: """
        const date = new Date("2026-07-01T01:02:03Z");
        const explicitZone = {timeZone: "UTC"};
        const localeCases = [
          ["toLocaleString", {year: "numeric", hour: "2-digit"}],
          ["toLocaleDateString", {year: "numeric", month: "2-digit", day: "2-digit"}],
          ["toLocaleTimeString", {hour: "2-digit", minute: "2-digit", hourCycle: "h23"}]
        ];
        const expectedLocale = (timeZone) => localeCases.map(([method, fields]) =>
          date[method]("en-US", {...fields, timeZone}));
        const explicitStrings = expectedLocale("UTC");
        const siteStrings = expectedLocale("America/New_York");
        """)
        assertScript(context, """
        const parts = [date.getFullYear(), date.getMonth(), date.getDate(), date.getDay(),
                       date.getHours(), date.getMinutes(), date.getSeconds(), date.getTimezoneOffset()];
        if (parts.join() !== "2026,5,30,2,21,2,3,240") throw new Error("Wrong local date parts: " + parts);
        if (date.toString() !== "Tue Jun 30 2026 21:02:03 GMT-0400") throw new Error("Wrong local date string");
        if (new Date("2026-01-01T12:00:00Z").getTimezoneOffset() !== 300) throw new Error("Wrong winter offset");
        for (const [index, [method, options]] of localeCases.entries()) {
          if (date[method]("en-US", options) !== siteStrings[index]) throw new Error(method + " ignored site zone");
          if (date[method]("en-US", {...options, ...explicitZone}) !== explicitStrings[index]) {
            throw new Error(method + " ignored explicit zone");
          }
        }
        if (new Intl.DateTimeFormat().resolvedOptions().timeZone !== "America/New_York" ||
            new Intl.DateTimeFormat("en-US", explicitZone).resolvedOptions().timeZone !== "UTC") {
          throw new Error("Wrong Intl date formatter zone");
        }
        true;
        """)
    }

    func testLanguageAloneDoesNotChangeDatesOrApplyToADifferentOrigin() throws {
        let context = try XCTUnwrap(JSContext())
        let script = SiteEnvironment(language: "fr").pageScript(origin: "https://example.test")
        assertScript(context, """
        globalThis.location = {origin: "https://example.test:8443"};
        globalThis.Navigator = function Navigator() {};
        const nativeHours = Date.prototype.getHours;
        const nativeString = Date.prototype.toString;
        \(script)
        if (new Navigator().language !== undefined) throw new Error("Applied to another port");
        location.origin = "https://example.test";
        \(script)
        new Navigator().language === "fr" && Date.prototype.getHours === nativeHours &&
            Date.prototype.toString === nativeString;
        """)
    }

    private func contextWithSiteTimeZone(prelude: String) throws -> JSContext {
        let context = try XCTUnwrap(JSContext())
        let city = try XCTUnwrap(SiteEnvironmentCity.find("new_york"))
        assertScript(context, """
        globalThis.location = {origin: "https://example.test"};
        globalThis.Navigator = function Navigator() {};
        \(prelude)
        \(city.environment.pageScript(origin: "https://example.test"))
        true;
        """)
        return context
    }

    private func assertScript(_ context: JSContext, _ source: String, line: UInt = #line) {
        let value = context.evaluateScript(source)
        XCTAssertNil(context.exception?.toString(), line: line)
        XCTAssertTrue(value?.toBool() == true, line: line)
    }
}

@MainActor
final class FindInPageLifecycleTests: XCTestCase {
    func testQueryChangeDismissAndDocumentReplacementRejectLateReplies() async throws {
        for change in 0..<3 {
            let browser = BrowserSession(dataStore: BrowserDataStore(persistenceURL: nil))
            defer { browser.closeWindow() }
            let tab = try XCTUnwrap(browser.activeTab)
            tab.stop()
            var reply: CheckedContinuation<Bool, Never>?
            let model = FindInPageModel { _, _ in await withCheckedContinuation { reply = $0 } }
            model.text = "synthetic private term"
            model.find(in: tab)
            try await waitForReviewCondition { reply != nil }
            switch change {
            case 0: model.text = "a different query"
            case 1: model.invalidate()
            default: browser.close(tab.id)
            }
            reply?.resume(returning: true)
            for _ in 0..<10 { await Task.yield() }
            XCTAssertNil(model.message)
            let nextPresentation = FindInPageModel()
            XCTAssertTrue(nextPresentation.text.isEmpty)
            XCTAssertNil(nextPresentation.message)
        }
    }

    func testOlderReplyCannotReplaceNewerQueryResult() async throws {
        let browser = BrowserSession(dataStore: BrowserDataStore(persistenceURL: nil))
        defer { browser.closeWindow() }
        let tab = try XCTUnwrap(browser.activeTab)
        tab.stop()
        var replies: [String: CheckedContinuation<Bool, Never>] = [:]
        let model = FindInPageModel { _, query in await withCheckedContinuation { replies[query] = $0 } }
        model.text = "first"; model.find(in: tab)
        try await waitForReviewCondition { replies["first"] != nil }
        model.text = "second"; model.find(in: tab)
        try await waitForReviewCondition { replies["second"] != nil }
        replies["second"]?.resume(returning: false)
        for _ in 0..<10 { await Task.yield() }
        let latest = model.message?.text
        XCTAssertNotNil(latest)
        replies["first"]?.resume(returning: true)
        for _ in 0..<10 { await Task.yield() }
        XCTAssertEqual(model.message?.text, latest)
    }
}

@MainActor
final class AssistantOperationLifetimeTests: XCTestCase {
    func testDeactivatingOneWindowPreservesOtherWindowOperationAndBusyState() async {
        let first = AssistantOperationLifetime(applicationIsActive: { true })
        let second = AssistantOperationLifetime(applicationIsActive: { true })
        first.attach(sceneID: "first", isActive: true)
        second.attach(sceneID: "second", isActive: true)
        let firstConsent = first.generation, secondConsent = second.generation
        var firstBusy = true, secondBusy = true
        let firstReset = first.sceneDeactivated.sink { firstBusy = false }
        let secondReset = second.sceneDeactivated.sink { secondBusy = false }
        defer { firstReset.cancel(); secondReset.cancel(); first.invalidate(); second.invalidate() }
        let firstTask = Task { _ = try? await Task.sleep(for: .seconds(60)) }
        let secondTask = Task { _ = try? await Task.sleep(for: .seconds(60)) }
        first.operation = firstTask; second.operation = secondTask
        // Both observers receive the same event, but only its owner may react.
        first.deactivateScene("first"); second.deactivateScene("first")
        XCTAssertTrue(firstTask.isCancelled)
        XCTAssertNil(first.operation)
        XCTAssertFalse(first.isCurrent(firstConsent))
        XCTAssertFalse(firstBusy)
        XCTAssertFalse(secondTask.isCancelled)
        XCTAssertNotNil(second.operation)
        XCTAssertTrue(second.isCurrent(secondConsent))
        XCTAssertTrue(secondBusy)
        first.activateScene("first"); second.activateScene("first")
        XCTAssertFalse(first.isCurrent(firstConsent))
        XCTAssertTrue(first.isCurrent(first.generation))
        XCTAssertTrue(second.isCurrent(secondConsent))
    }

    func testInactiveThenImmediateForegroundRevokesConfirmationAndIgnoresUncancellableReply() async throws {
        let lifetime = AssistantOperationLifetime(applicationIsActive: { true })
        let consent = lifetime.generation
        var reply: CheckedContinuation<String, Never>?
        var published = ""
        lifetime.operation = Task { @MainActor in
            let result = await withCheckedContinuation { reply = $0 }
            if lifetime.isCurrent(consent) { published = result }
        }
        try await waitForReviewCondition { reply != nil }
        let task = lifetime.operation
        NotificationCenter.default.post(name: UIApplication.willResignActiveNotification, object: nil)
        NotificationCenter.default.post(name: UIApplication.didBecomeActiveNotification, object: nil)
        XCTAssertTrue(task?.isCancelled == true)
        XCTAssertFalse(lifetime.isCurrent(consent))
        XCTAssertNil(lifetime.operation)
        reply?.resume(returning: "synthetic stale model reply")
        await task?.value
        XCTAssertTrue(published.isEmpty)
    }

    func testCloseRevokesConsentAndCancelsEvenBeforeTaskStarts() async {
        let lifetime = AssistantOperationLifetime(applicationIsActive: { true })
        let consent = lifetime.generation
        var sent = false
        let task = Task { @MainActor in
            if lifetime.isCurrent(consent), !Task.isCancelled { sent = true }
        }
        lifetime.operation = task
        lifetime.invalidate() // Both assistants use this on close and disappearance.
        await task.value
        XCTAssertFalse(sent)
        XCTAssertFalse(lifetime.isCurrent(consent))
        XCTAssertTrue(task.isCancelled)
    }
}

@MainActor
final class BrowserJavaScriptDialogTests: XCTestCase {
    func testReleasedDialogCompletesWithSafeDefault() async throws {
        var count = 0
        var dialog: BrowserJavaScriptDialog? = BrowserJavaScriptDialog(origin: "http://localhost", message: "Synthetic", kind: .confirm) {
            XCTAssertFalse($0); XCTAssertNil($1); count += 1
        }
        weak var released = dialog
        dialog = nil
        try await waitForReviewCondition { count == 1 }
        XCTAssertNil(released)
        XCTAssertEqual(count, 1)
    }
    func testEveryCompletionIsExactlyOnceAndDismissalUsesSafeDefaults() {
        for kind in [BrowserJavaScriptDialog.Kind.alert, .confirm, .prompt("initial"), .openExternalApp] {
            var results: [(Bool, String?)] = []
            let dialog = BrowserJavaScriptDialog(origin: "http://127.0.0.1:8768", message: "Synthetic dialog", kind: kind) {
                results.append(($0, $1))
            }
            dialog.finish(accept: false)
            dialog.finish(accept: true, text: "late reply")
            XCTAssertEqual(results.count, 1)
            XCTAssertFalse(results[0].0)
            XCTAssertNil(results[0].1)
            XCTAssertEqual(dialog.controller.title, "http://127.0.0.1:8768")
        }
    }

    func testBackgroundNotificationCompletesOnceAndAcceptedPromptKeepsEmptyInput() {
        var cancelled = 0
        let pending = BrowserJavaScriptDialog(origin: "http://localhost:8768", message: "Synthetic confirm", kind: .confirm) { accepted, _ in
            XCTAssertFalse(accepted); cancelled += 1
        }
        NotificationCenter.default.post(name: UIApplication.willResignActiveNotification, object: nil)
        NotificationCenter.default.post(name: UIApplication.willResignActiveNotification, object: nil)
        pending.finish(accept: true)
        XCTAssertEqual(cancelled, 1)
        var input: String?
        let prompt = BrowserJavaScriptDialog(origin: "http://localhost:8768", message: "Synthetic prompt", kind: .prompt("default")) {
            XCTAssertTrue($0); input = $1
        }
        XCTAssertEqual(prompt.controller.textFields?.first?.text, "default")
        prompt.finish(accept: true, text: "")
        XCTAssertEqual(input, "")
    }
}

@MainActor
final class BrowserWebsiteDataClearingTests: XCTestCase {
    func testSelectedSiteRemovalKeepsBothWindowsAndOtherCookies() async throws {
        let first = BrowserSession(dataStore: BrowserDataStore(persistenceURL: nil))
        let second = BrowserSession(dataStore: first.dataStore)
        defer { first.closeWindow(); second.closeWindow() }
        let stores = [WKWebsiteDataStore.nonPersistent(), WKWebsiteDataStore.nonPersistent()]
        let coordinators = stores.map { ClearingStoreCoordinator(stores: [$0]) }
        let sessions = [first, second]
        for (i, session) in sessions.enumerated() {
            session.hostCoordinator = coordinators[i]
            _ = try session.createGroup(name: "测试")
            for domain in ["erase.example", "keep.example"] {
                let cookie = try XCTUnwrap(HTTPCookie(properties: [
                    .domain: domain, .path: "/", .name: "sample", .value: "ok"
                ]))
                await stores[i].httpCookieStore.setCookie(cookie)
            }
        }
        let tabs = sessions.map { $0.standardTabs.map(\.instanceID) }
        let groups = sessions.map { $0.groups.map(\.id) }
        let records = await stores[0].dataRecords(ofTypes: WKWebsiteDataStore.allWebsiteDataTypes())
        let selected = try XCTUnwrap(records.first { $0.displayName == "erase.example" })
        await first.clearWebsiteData(records: [])
        let before = await stores[0].httpCookieStore.allCookies()
        XCTAssertEqual(before.count, 2)
        await first.clearWebsiteData(records: [selected])
        XCTAssertEqual(tabs, sessions.map { $0.standardTabs.map(\.instanceID) })
        XCTAssertEqual(groups, sessions.map { $0.groups.map(\.id) })
        for store in stores {
            let cookies = await store.httpCookieStore.allCookies()
            XCTAssertEqual(cookies.map(\.domain), ["keep.example"])
        }
    }

    func testClearWaitsForDisposalAndCapturesAllOrdinaryStoresBeforeProfileAndRegistryChanges() async throws {
        let first = BrowserSession(dataStore: BrowserDataStore(persistenceURL: nil))
        let second = BrowserSession(dataStore: first.dataStore)
        defer { first.closeWindow(); second.closeWindow() }
        let firstStore = WKWebsiteDataStore.nonPersistent(), secondStore = WKWebsiteDataStore.nonPersistent()
        let firstCoordinator = ClearingStoreCoordinator(stores: [firstStore])
        let secondCoordinator = ClearingStoreCoordinator(stores: [secondStore])
        first.hostCoordinator = firstCoordinator; second.hostCoordinator = secondCoordinator
        let oldTab = try XCTUnwrap(first.activeTab)
        let oldView = oldTab.webView
        let scene = try XCTUnwrap(UIApplication.shared.connectedScenes.first as? UIWindowScene)
        let window = UIWindow(windowScene: scene)
        window.frame = CGRect(x: 0, y: 0, width: 390, height: 600)
        window.rootViewController = UIViewController(); window.makeKeyAndVisible()
        window.rootViewController?.view.addSubview(oldView)
        defer { window.isHidden = true }
        first.switchProfile(to: .privateMode)
        let privateTab = try XCTUnwrap(first.activeTab), privateStore = privateTab.websiteDataStore
        let cookie = try XCTUnwrap(HTTPCookie(properties: [
            .domain: "localhost", .path: "/", .name: "synthetic", .value: "retained-private-value"
        ]))
        for store in [firstStore, secondStore, privateStore] { await store.httpCookieStore.setCookie(cookie) }
        first.switchProfile(to: .standard)
        firstCoordinator.onClose = {
            first.switchProfile(to: .privateMode)
            first.hostCoordinator = nil
        }
        await first.clearWebsiteData()
        XCTAssertTrue(oldTab.isDisposed)
        XCTAssertTrue(firstCoordinator.closed.contains(oldTab.instanceID))
        XCTAssertEqual(firstCoordinator.stores.count, 0, "The captured store must be cleared after registry unbind")
        XCTAssertTrue(first.privateTabs.contains { $0 === privateTab })
        XCTAssertTrue(first.activeTab === privateTab)
        XCTAssertNil(oldView.load(URLRequest(url: URL(string: "http://localhost/late")!)))
        let firstCookies = await firstStore.httpCookieStore.allCookies()
        let secondCookies = await secondStore.httpCookieStore.allCookies()
        let privateCookies = await privateStore.httpCookieStore.allCookies()
        XCTAssertTrue(firstCookies.isEmpty)
        XCTAssertTrue(secondCookies.isEmpty)
        XCTAssertEqual(privateCookies.first { $0.name == "synthetic" }?.value, "retained-private-value")
        XCTAssertTrue(first.consumeRetiredPrivateWebsiteDataStores().isEmpty)
    }
}

@MainActor
final class BrowserMediaAndPolicyNavigationTests: XCTestCase {
    private let windows = WebKitTestWindows()

    override func tearDown() async throws {
        windows.close()
    }

    func testNewTabsAndReboundStoresAllowInlineMediaPlaybackWhileHonoringMediaGesturePreference() throws {
        let suite = "aegis-media-playback-" + UUID().uuidString
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suite))
        defer { defaults.removePersistentDomain(forName: suite) }

        let preferences = BrowserPreferences(defaults: defaults)
        let defaultSession = BrowserSession(dataStore: BrowserDataStore(persistenceURL: nil), preferences: preferences)
        defer { defaultSession.closeWindow() }
        let defaultTab = try XCTUnwrap(defaultSession.activeTab)
        XCTAssertTrue(defaultTab.webView.configuration.allowsInlineMediaPlayback)
        XCTAssertEqual(defaultTab.webView.configuration.mediaTypesRequiringUserActionForPlayback, .all)

        defaultTab.rebindWebsiteDataStore(.nonPersistent(), host: "video.example")
        XCTAssertTrue(defaultTab.webView.configuration.allowsInlineMediaPlayback)
        XCTAssertEqual(defaultTab.webView.configuration.mediaTypesRequiringUserActionForPlayback, .all)

        var values = preferences.values
        values.requireMediaGesture = false
        try preferences.save(values)
        let autoplaySession = BrowserSession(dataStore: BrowserDataStore(persistenceURL: nil), preferences: preferences)
        defer { autoplaySession.closeWindow() }
        let autoplayTab = try XCTUnwrap(autoplaySession.activeTab)
        XCTAssertTrue(autoplayTab.webView.configuration.allowsInlineMediaPlayback)
        XCTAssertEqual(autoplayTab.webView.configuration.mediaTypesRequiringUserActionForPlayback, [])
    }

    func testSuppliedPopupConfigurationPreservesGesturePolicy() async throws {
        let session = BrowserSession(dataStore: BrowserDataStore(persistenceURL: nil))
        defer { session.closeWindow() }
        let tab = try XCTUnwrap(session.activeTab)
        try await tab.prepareContentRulesForTests()
        let config = WKWebViewConfiguration()
        config.websiteDataStore = tab.websiteDataStore
        config.allowsInlineMediaPlayback = false
        config.mediaTypesRequiringUserActionForPlayback = .audio
        var request = URLRequest(url: URL(string: "https://video.example/form")!)
        request.httpMethod = "POST"
        let open = try XCTUnwrap(tab.onNewWindow)
        guard case .opened(let child?) = open(config, request, false) else {
            return XCTFail("Expected WebKit to own the POST popup")
        }
        XCTAssertTrue(child.configuration.allowsInlineMediaPlayback)
        XCTAssertEqual(child.configuration.mediaTypesRequiringUserActionForPlayback, .audio)
    }

    func testBlockedAppRedirectChainPreservesCommittedVideoPageWithoutLoadingError() async throws {
        try await assertBlockedAppRedirect(script: "location.href = target; return true;")
    }

    func testSameHostAnchorRedirectBlocksExternalAppButExplicitLinkStillPrompts() async throws {
        try await assertBlockedAppRedirect(script: """
            const link = document.createElement('a')
            link.href = '/store-redirect'
            document.body.append(link)
            link.click()
            return true
            """, checkExplicitLink: true)
    }

    func testExplicitAppLinkWhileSameHostAnchorIsPendingStillPrompts() async throws {
        let server = try PolicyRedirectLoopbackServer()
        defer { server.stop() }
        let port = try await server.waitForPort()
        let video = try XCTUnwrap(URL(string: "http://127.0.0.1:\(port)/video"))
        let session = BrowserSession(dataStore: BrowserDataStore(persistenceURL: nil))
        session.switchProfile(to: .privateMode)
        defer { session.closeWindow() }
        let tab = try XCTUnwrap(session.activeTab)
        let view = tab.webView
        windows.attach(view)
        let window = try XCTUnwrap(view.window)
        let presenter = UIViewController()
        window.rootViewController = presenter
        presenter.view.addSubview(view)
        try await tab.prepareContentRulesForTests()
        tab.load(video)
        try await waitForMediaPolicyCondition(seconds: 15) { !tab.isLoading && tab.url == video }

        // Keep both anchors in the original document. The server never answers /pending.
        _ = try await view.evaluateJavaScript("""
            const slow = document.createElement('a')
            slow.href = '/pending'
            const direct = document.createElement('a')
            direct.href = 'itms-appss://apps.apple.com/us/app/test/id1092031003'
            document.body.append(slow, direct)
            slow.click()
            """)
        try await waitForMediaPolicyCondition(seconds: 10) {
            server.hasPendingRequest && tab.isLoading && tab.currentNavigationForTests != nil
        }
        let navigation = try XCTUnwrap(tab.currentNavigationForTests)
        let attempt = tab.currentAttemptIDForTests
        // WebKit can cancel /pending before delivering the external link's policy action.
        let originalDelegate = view.navigationDelegate
        let delegate = PendingLinkDelegate(tab: tab, pending: navigation)
        view.navigationDelegate = delegate
        defer { view.navigationDelegate = originalDelegate }
        _ = try await view.evaluateJavaScript("direct.click()")
        try await waitForMediaPolicyCondition(seconds: 5) {
            tab.javaScriptDialog != nil || tab.lastPolicyIntervention?.kind == .blocked
        }
        XCTAssertNil(tab.lastPolicyIntervention)
        let dialog = try XCTUnwrap(tab.javaScriptDialog)
        XCTAssertTrue(dialog.controller.message?.contains("itms-appss:") == true)
        dialog.cancel()
        XCTAssertNil(tab.javaScriptDialog)
        let documentURL = try await view.evaluateJavaScript("document.URL") as? String
        XCTAssertEqual(documentURL, video.absoluteString)
        XCTAssertEqual(tab.currentAttemptIDForTests, attempt)
        XCTAssertTrue(tab.currentNavigationForTests === navigation)
        XCTAssertTrue(tab.isLoading)
        XCTAssertNil(tab.lastPolicyIntervention)
        XCTAssertNil(tab.loadingError)
        XCTAssertNil(tab.lastMainFrameFailure)

        try await waitForMediaPolicyCondition(seconds: 5) { delegate.cancellation != nil }
        let cancellation = try XCTUnwrap(delegate.cancellation)
        view.navigationDelegate = originalDelegate
        tab.webView(view, didFailProvisionalNavigation: navigation, withError: cancellation)
        try await waitForMediaPolicyCondition(seconds: 5) { !tab.isLoading && !view.isLoading }
        XCTAssertNil(tab.currentNavigationForTests)
        XCTAssertEqual(tab.url, video)
        let restoredURL = try await view.evaluateJavaScript("document.URL") as? String
        XCTAssertEqual(restoredURL, video.absoluteString)
        XCTAssertNil(tab.lastPolicyIntervention)
        XCTAssertNil(tab.loadingError)
        XCTAssertNil(tab.lastMainFrameFailure)
    }

    func testProtectedExternalRedirectPreservesDocumentAndHistoryTracking() async throws {
        let server = try PolicyRedirectLoopbackServer()
        defer { server.stop() }
        let port = try await server.waitForPort()
        let video = try XCTUnwrap(URL(string: "http://127.0.0.1:\(port)/video"))
        let host = try XCTUnwrap(video.host)
        let store = WKWebsiteDataStore.nonPersistent()
        let coordinator = ClearingStoreCoordinator(stores: [store])
        coordinator.protectedHost = host
        let session = BrowserSession(dataStore: BrowserDataStore(persistenceURL: nil))
        defer { withExtendedLifetime(coordinator) { session.closeWindow() } }
        session.hostCoordinator = coordinator
        let tab = try XCTUnwrap(session.activeTab)
        tab.rebindWebsiteDataStore(store, host: host)
        let view = tab.webView
        windows.attach(view)
        try await tab.prepareContentRulesForTests()
        tab.load(video)
        try await waitForMediaPolicyCondition(seconds: 15) { !tab.isLoading && tab.url == video }
        XCTAssertTrue(tab.hasCommittedLocationProtection)
        let sequence = try XCTUnwrap(tab.liveCommittedDocumentSequence)
        _ = try await view.evaluateJavaScript("location.assign('/store-redirect')")
        try await waitForMediaPolicyCondition(seconds: 15) {
            server.hasStoreRedirect && !tab.isLoading && !view.isLoading
        }
        try await Task.sleep(for: .milliseconds(300))
        XCTAssertNil(tab.javaScriptDialog)
        XCTAssertNil(tab.lastPolicyIntervention)
        XCTAssertNil(tab.loadingError)
        XCTAssertNil(tab.lastMainFrameFailure)
        XCTAssertEqual(tab.addressBarURL, video)
        let next = video.deletingLastPathComponent().appendingPathComponent("next-video")
        _ = try await view.evaluateJavaScript("history.pushState({}, '', '/next-video')")
        try await waitForMediaPolicyCondition(seconds: 5) { tab.addressBarURL == next }
        XCTAssertEqual(tab.requestedURL, next)
        XCTAssertEqual(tab.liveCommittedDocumentURL, next)
        XCTAssertEqual(tab.liveCommittedDocumentSequence, sequence)
        XCTAssertTrue(tab.hasCommittedLocationProtection)
        XCTAssertNil(tab.safeRouteReloadRequest)
        XCTAssertNil(tab.websiteRouteControlURL)
    }

    func testSameHostFormRedirectBlocksExternalApp() async throws {
        try await assertBlockedAppRedirect(script: """
            const form = document.createElement('form')
            form.method = 'POST'
            form.action = '/store-post-redirect'
            document.body.append(form)
            form.requestSubmit()
            return true
            """)
    }

    private func assertBlockedAppRedirect(script: String, checkExplicitLink: Bool = false) async throws {
        let server = try PolicyRedirectLoopbackServer()
        defer { server.stop() }
        let port = try await server.waitForPort()
        let videoURL = try XCTUnwrap(URL(string: "http://127.0.0.1:\(port)/video"))

        let suite = "aegis-policy-redirect-" + UUID().uuidString
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suite))
        defer { defaults.removePersistentDomain(forName: suite) }
        let preferences = BrowserPreferences(defaults: defaults)
        let session = BrowserSession(dataStore: BrowserDataStore(persistenceURL: nil), preferences: preferences)
        session.switchProfile(to: .privateMode)
        defer { session.closeWindow() }

        let tab = try XCTUnwrap(session.activeTab)
        windows.attach(tab.webView)
        if checkExplicitLink {
            let window = try XCTUnwrap(tab.webView.window)
            let presenter = UIViewController()
            window.rootViewController = presenter
            presenter.view.addSubview(tab.webView)
        }
        try await tab.prepareContentRulesForTests()

        tab.load(videoURL)
        try await waitForMediaPolicyCondition(seconds: 15) { !tab.isLoading && tab.url == videoURL }
        XCTAssertNil(tab.loadingError)
        XCTAssertEqual(tab.addressBarURL, videoURL)

        let hopURL = "http://localhost:\(port)/hop"
        _ = try await tab.webView.callAsyncJavaScript(
            script,
            arguments: ["target": hopURL],
            in: nil,
            contentWorld: .page
        )

        try await waitForMediaPolicyCondition(seconds: 15) {
            tab.lastPolicyIntervention?.kind == .blocked && !tab.isLoading
        }
        // Let any trailing WebKitErrorDomain/102 provisional failure callback settle.
        try await Task.sleep(for: .milliseconds(300))

        XCTAssertEqual(tab.lastPolicyIntervention?.kind, .blocked)
        XCTAssertTrue(tab.lastPolicyIntervention?.reasonCodes.contains("unsupported_top_level_scheme") == true)
        XCTAssertNil(tab.loadingError)
        XCTAssertNil(tab.lastMainFrameFailure)
        XCTAssertFalse(tab.isLoading)
        XCTAssertEqual(tab.url, videoURL)
        XCTAssertEqual(tab.requestedURL, videoURL)
        XCTAssertEqual(tab.addressBarURL, videoURL)

        XCTAssertNil(tab.javaScriptDialog)
        let inlineReady = try await tab.webView.callAsyncJavaScript(
            "return document.querySelector('video')?.hasAttribute('playsinline') === true;",
            arguments: [:],
            in: nil,
            contentWorld: .page
        ) as? Bool
        XCTAssertEqual(inlineReady, true)

        let loadsBeforeReload = server.videoRequestCount
        tab.reload()
        try await waitForMediaPolicyCondition(seconds: 15) {
            server.videoRequestCount > loadsBeforeReload && !tab.isLoading
        }
        XCTAssertNil(tab.loadingError)
        XCTAssertEqual(tab.addressBarURL, videoURL)

        if checkExplicitLink {
            _ = try await tab.webView.evaluateJavaScript("""
                const direct = document.createElement('a')
                direct.href = 'itms-appss://apps.apple.com/us/app/test/id1092031003'
                document.body.append(direct)
                direct.click()
                """)
            try await waitForMediaPolicyCondition(seconds: 5) { tab.javaScriptDialog != nil }
            let dialog = try XCTUnwrap(tab.javaScriptDialog)
            XCTAssertTrue(dialog.controller.message?.contains("itms-appss:") == true)
            dialog.cancel()
            XCTAssertEqual(tab.addressBarURL, videoURL)
        }
    }

    func testDownloadResponseHandoffDoesNotSurfaceFrameLoadInterruptedError() async throws {
        try await assertDownloadSurvival(activateFragment: false)
    }

    func testDownloadSurvivorAcceptsFragmentThenNormalNavigation() async throws {
        try await assertDownloadSurvival(activateFragment: true)
    }

    private func assertDownloadSurvival(activateFragment: Bool) async throws {
        let server = try PolicyRedirectLoopbackServer()
        defer { server.stop() }
        let port = try await server.waitForPort()
        let videoURL = try XCTUnwrap(URL(string: "http://127.0.0.1:\(port)/video"))
        let downloadURL = try XCTUnwrap(URL(string: "http://127.0.0.1:\(port)/clip.bin"))

        let suite = "aegis-download-handoff-" + UUID().uuidString
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suite))
        defer { defaults.removePersistentDomain(forName: suite) }
        let preferences = BrowserPreferences(defaults: defaults)
        let session = BrowserSession(dataStore: BrowserDataStore(persistenceURL: nil), preferences: preferences)
        session.switchProfile(to: .privateMode)
        defer { session.closeWindow() }

        let tab = try XCTUnwrap(session.activeTab)
        var handedOffDownloads: [URL] = []
        tab.onDownload = { handedOffDownloads.append($0) }
        windows.attach(tab.webView)
        try await tab.prepareContentRulesForTests()

        tab.load(videoURL)
        try await waitForMediaPolicyCondition(seconds: 15) { !tab.isLoading && tab.url == videoURL }

        let document = try XCTUnwrap(tab.liveCommittedDocumentSequence)
        _ = try await tab.webView.callAsyncJavaScript(
            "location.href = target; return true;",
            arguments: ["target": downloadURL.absoluteString],
            in: nil,
            contentWorld: .page
        )

        try await waitForMediaPolicyCondition(seconds: 15) {
            handedOffDownloads.contains(downloadURL) && !tab.isLoading
        }
        try await Task.sleep(for: .milliseconds(300))

        XCTAssertEqual(handedOffDownloads, [downloadURL])
        XCTAssertNil(tab.loadingError)
        XCTAssertNil(tab.lastMainFrameFailure)
        XCTAssertEqual(tab.url, videoURL)
        XCTAssertEqual(tab.requestedURL, videoURL)
        XCTAssertEqual(tab.addressBarURL, videoURL)

        if activateFragment {
            let chapter = try XCTUnwrap(URL(string: videoURL.absoluteString + "#chapter"))
            let next = videoURL.deletingLastPathComponent().appendingPathComponent("final-video")
            let before = server.videoRequestCount
            _ = try await tab.webView.evaluateJavaScript("""
                const link = document.createElement('a')
                link.href = '#chapter'
                document.body.append(link)
                link.click()
                """)
            try await waitForMediaPolicyCondition(seconds: 5) {
                !tab.isLoading && tab.addressBarURL == chapter && tab.liveCommittedDocumentURL == chapter
            }
            XCTAssertEqual(tab.requestedURL, chapter)
            XCTAssertEqual(server.videoRequestCount, before)
            XCTAssertEqual(tab.liveCommittedDocumentSequence, document)
            XCTAssertNil(tab.websiteRouteControlURL)
            XCTAssertNil(tab.safeRouteReloadRequest)
            _ = try await tab.webView.evaluateJavaScript("location.assign('/final-video')")
            try await waitForMediaPolicyCondition(seconds: 15) {
                !tab.isLoading && tab.liveCommittedDocumentURL == next && server.videoRequestCount > before
            }
            XCTAssertNotEqual(tab.liveCommittedDocumentSequence, document)
            XCTAssertEqual(tab.addressBarURL, next)
            XCTAssertNil(tab.loadingError)
            return
        }

        for (method, path) in [("pushState", "next-video"), ("replaceState", "final-video")] {
            let address = videoURL.deletingLastPathComponent().appendingPathComponent(path)
            _ = try await tab.webView.evaluateJavaScript("history.\(method)({}, '', '/\(path)')")
            try await waitForMediaPolicyCondition(seconds: 5) { tab.addressBarURL == address }
            XCTAssertEqual(tab.requestedURL, address)
            XCTAssertEqual(tab.liveCommittedDocumentURL, address)
            XCTAssertEqual(tab.liveCommittedDocumentSequence, document)
            XCTAssertNil(tab.websiteRouteControlURL)
            XCTAssertNil(tab.safeRouteReloadRequest)
        }
        let before = server.videoRequestCount
        tab.reload()
        try await waitForMediaPolicyCondition(seconds: 15) {
            server.videoRequestCount > before && !tab.isLoading
        }
        XCTAssertEqual(tab.addressBarURL, videoURL.deletingLastPathComponent().appendingPathComponent("final-video"))
        XCTAssertNil(tab.loadingError)
    }

    func testLateDownloadResponseCannotCancelDeferredAddress() async throws {
        let server = try PolicyRedirectLoopbackServer()
        defer { server.stop() }
        let port = try await server.waitForPort()
        let first = URL(string: "http://127.0.0.1:\(port)/pending")!
        let next = URL(string: "http://127.0.0.1:\(port)/video")!
        let session = BrowserSession(dataStore: BrowserDataStore(persistenceURL: nil))
        defer { session.closeWindow() }
        let tab = try XCTUnwrap(session.activeTab)
        windows.attach(tab.webView)
        try await tab.prepareContentRulesForTests()
        tab.onDownload = { _ in }
        tab.load(first)
        try await waitForMediaPolicyCondition(seconds: 10) { server.hasPendingRequest }
        let old = try XCTUnwrap(tab.currentNavigationForTests)
        tab.loadFromAddressBar(next)
        let id = tab.currentAttemptIDForTests
        XCTAssertTrue(tab.currentNavigationForTests === old)
        tab.handOffDownloadResponse(first, in: tab.webView)
        XCTAssertEqual(tab.mainFrameRouteTargetURL, next)
        XCTAssertEqual(tab.addressBarURL, next)
        tab.webView(tab.webView, didFailProvisionalNavigation: old,
                    withError: NSError(domain: "WebKitErrorDomain", code: 102))
        XCTAssertEqual(tab.currentAttemptIDForTests, id)
        XCTAssertTrue(tab.isLoading)
        try await waitForMediaPolicyCondition(seconds: 15) {
            server.videoRequestCount > 0 && !tab.isLoading && tab.addressBarURL == next
        }
        XCTAssertNil(tab.loadingError)
    }

    func testIndependentDownloadKeepsTimeoutRetry() async throws {
        try await assertIndependentDownloadKeepsTimeoutRetry(host: "127.0.0.1")
    }

    func testIndependentDownloadKeepsCrossHostTimeoutRetry() async throws {
        try await assertIndependentDownloadKeepsTimeoutRetry(host: "localhost")
    }

    func testSanitizedDownloadKeepsTimeoutRetry() async throws {
        try await assertIndependentDownloadKeepsTimeoutRetry(host: "127.0.0.1", query: "?utm_source=fixture")
    }

    func testSanitizedDownloadKeepsCrossHostTimeoutRetry() async throws {
        try await assertIndependentDownloadKeepsTimeoutRetry(host: "localhost", query: "?utm_source=fixture&part=2",
                                                            expectedQuery: "?part=2")
    }

    private func assertIndependentDownloadKeepsTimeoutRetry(
        host: String, query: String = "", expectedQuery: String = ""
    ) async throws {
        let server = try PolicyRedirectLoopbackServer()
        defer { server.stop() }
        let port = try await server.waitForPort()
        let video = URL(string: "http://127.0.0.1:\(port)/video")!
        let pending = URL(string: "http://\(host):\(port)/pending")!
        let suite = "aegis-independent-download-" + UUID().uuidString
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suite))
        defer { defaults.removePersistentDomain(forName: suite) }
        let preferences = BrowserPreferences(defaults: defaults)
        XCTAssertTrue(preferences.values.linkSanitization)
        let session = BrowserSession(dataStore: BrowserDataStore(persistenceURL: nil), preferences: preferences)
        defer { session.closeWindow() }
        let tab = try XCTUnwrap(session.activeTab)
        windows.attach(tab.webView)
        try await tab.prepareContentRulesForTests()
        var downloads: [URL] = []
        tab.onDownload = { downloads.append($0) }
        tab.load(video)
        try await waitForMediaPolicyCondition(seconds: 15) { !tab.isLoading && tab.url == video }
        tab.load(pending)
        try await waitForMediaPolicyCondition(seconds: 10) { server.hasPendingRequest }
        let nav = try XCTUnwrap(tab.currentNavigationForTests)
        tab.webView(tab.webView, didFailProvisionalNavigation: nav,
                    withError: NSError(domain: NSURLErrorDomain, code: NSURLErrorTimedOut))
        tab.webView.stopLoading()
        let failure = try XCTUnwrap(tab.lastMainFrameFailure)
        XCTAssertEqual(tab.requestedURL, pending)
        XCTAssertEqual(tab.liveCommittedDocumentURL, video)
        let sequence = try XCTUnwrap(tab.liveCommittedDocumentSequence)
        XCTAssertTrue(tab.loadingErrorAllowsProxyRetry)
        _ = try await tab.webView.evaluateJavaScript("""
            const link = document.createElement('a')
            link.href = '/clip.bin\(query)'
            link.download = 'clip.bin'
            document.body.append(link)
            link.click()
            """)
        try await waitForMediaPolicyCondition(seconds: 5) { !downloads.isEmpty }
        let expected = try XCTUnwrap(URL(string: "http://127.0.0.1:\(port)/clip.bin\(expectedQuery)"))
        XCTAssertEqual(downloads, [expected])
        XCTAssertEqual(tab.liveCommittedDocumentURL, video)
        XCTAssertNotNil(tab.loadingError)
        XCTAssertEqual(tab.liveCommittedDocumentSequence, sequence)
        XCTAssertEqual(tab.requestedURL, pending)
        XCTAssertFalse(tab.isLoading)
        XCTAssertEqual(tab.lastMainFrameFailure?.failureID, failure.failureID)
        XCTAssertTrue(tab.loadingErrorAllowsProxyRetry)
        XCTAssertEqual(tab.websiteRouteControlURL, pending)
    }

    func testPolicyCancellationDoesNotMaskRealFailureForSameNavigation() throws {
        let session = BrowserSession(dataStore: BrowserDataStore(persistenceURL: nil))
        defer { session.closeWindow() }
        let tab = try XCTUnwrap(session.activeTab)
        let view = tab.webView
        view.navigationDelegate = nil
        let navigation = try XCTUnwrap(view.loadHTMLString("<html></html>", baseURL: nil))
        let target = URL(string: "https://video.example/clip.bin")!
        tab.adoptPolicyMainFrameNavigationForTests(url: target)
        tab.webView(view, didStartProvisionalNavigation: navigation)
        tab.onDownload = { _ in }
        tab.handOffDownloadResponse(target, in: view)
        XCTAssertFalse(tab.isLoading)
        tab.webView(view, didFailProvisionalNavigation: navigation,
                    withError: NSError(domain: NSURLErrorDomain, code: NSURLErrorTimedOut))
        XCTAssertEqual(tab.lastMainFrameFailure?.url, target)
        XCTAssertTrue(tab.loadingErrorAllowsProxyRetry)
    }

    func testUnattributedWebKitPolicyInterruptionStillReportsMainFrameFailure() async throws {
        let suite = "aegis-unattributed-102-" + UUID().uuidString
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suite))
        defer { defaults.removePersistentDomain(forName: suite) }
        let preferences = BrowserPreferences(defaults: defaults)
        let session = BrowserSession(dataStore: BrowserDataStore(persistenceURL: nil), preferences: preferences)
        session.switchProfile(to: .privateMode)
        defer { session.closeWindow() }

        let tab = try XCTUnwrap(session.activeTab)
        windows.attach(tab.webView)
        try await tab.prepareContentRulesForTests()

        let server = try PolicyRedirectLoopbackServer()
        defer { server.stop() }
        let port = try await server.waitForPort()
        let target = URL(string: "http://127.0.0.1:\(port)/pending")!
        tab.load(target)
        try await waitForMediaPolicyCondition(seconds: 5) { server.hasPendingRequest }
        let navigation = try XCTUnwrap(tab.currentNavigationForTests)
        tab.onDownload = { _ in }
        tab.handOffDownloadResponse(target.deletingLastPathComponent().appendingPathComponent("other.bin"), in: tab.webView)
        XCTAssertTrue(tab.isLoading)
        XCTAssertTrue(tab.currentNavigationForTests === navigation)

        tab.webView(
            tab.webView,
            didFailProvisionalNavigation: navigation,
            withError: NSError(
                domain: "WebKitErrorDomain",
                code: 102,
                userInfo: [NSLocalizedDescriptionKey: "Frame load interrupted"]
            )
        )

        XCTAssertNotNil(tab.loadingError)
        XCTAssertEqual(tab.lastMainFrameFailure?.url, target)
        XCTAssertFalse(tab.loadingErrorAllowsProxyRetry)
    }
}

@MainActor
private final class PendingLinkDelegate: NSObject, WKNavigationDelegate {
    private let tab: BrowserTab
    private let pending: WKNavigation
    private(set) var cancellation: Error?

    init(tab: BrowserTab, pending: WKNavigation) {
        self.tab = tab
        self.pending = pending
    }

    func webView(_ view: WKWebView, decidePolicyFor action: WKNavigationAction,
                 preferences: WKWebpagePreferences,
                 decisionHandler: @escaping @MainActor (WKNavigationActionPolicy, WKWebpagePreferences) -> Void) {
        tab.webView(view, decidePolicyFor: action, preferences: preferences, decisionHandler: decisionHandler)
    }

    func webView(_ view: WKWebView, didFailProvisionalNavigation nav: WKNavigation!, withError error: Error) {
        let failure = error as NSError
        if nav === pending, failure.domain == NSURLErrorDomain, failure.code == NSURLErrorCancelled,
           cancellation == nil {
            cancellation = error
            return
        }
        tab.webView(view, didFailProvisionalNavigation: nav, withError: error)
    }

    func webView(_ view: WKWebView, didFail nav: WKNavigation!, withError error: Error) {
        tab.webView(view, didFail: nav, withError: error)
    }

    func webViewWebContentProcessDidTerminate(_ view: WKWebView) {
        tab.webViewWebContentProcessDidTerminate(view)
    }
}

private final class PolicyRedirectLoopbackServer: @unchecked Sendable {
    private let listener: NWListener
    private let connections = Mutex<[NWConnection]>([])
    private let pending = Mutex<Bool>(false)
    var hasPendingRequest: Bool { pending.withLock { $0 } }
    private let storeRedirect = Mutex<Bool>(false)
    var hasStoreRedirect: Bool { storeRedirect.withLock { $0 } }
    private let videoLoads = Mutex<Int>(0)
    var videoRequestCount: Int { videoLoads.withLock { $0 } }

    init() throws {
        listener = try NWListener(using: .tcp, on: .any)
        listener.newConnectionHandler = { [weak self] connection in self?.accept(connection) }
        listener.start(queue: DispatchQueue(label: "aegis.tests.policy-redirect"))
    }

    func waitForPort() async throws -> UInt16 {
        let deadline = Date().addingTimeInterval(3)
        while (listener.port?.rawValue ?? 0) == 0, Date() < deadline {
            try await Task.sleep(for: .milliseconds(10))
        }
        let port = try XCTUnwrap(listener.port?.rawValue)
        XCTAssertGreaterThan(port, 0)
        return port
    }

    func stop() {
        listener.cancel()
        connections.withLock { active in
            active.forEach { $0.cancel() }
            active.removeAll()
        }
    }

    private func accept(_ connection: NWConnection) {
        connections.withLock { $0.append(connection) }
        connection.start(queue: DispatchQueue(label: "aegis.tests.policy-redirect.conn"))
        receive(connection, buffered: Data())
    }

    private func receive(_ connection: NWConnection, buffered: Data) {
        connection.receive(minimumIncompleteLength: 1, maximumLength: 16_384) { [weak self] data, _, _, _ in
            guard let self, let data, !data.isEmpty else { return }
            let bytes = buffered + data
            guard bytes.count < 65_536 else { connection.cancel(); return }
            let text = String(decoding: bytes, as: UTF8.self)
            guard let split = text.range(of: "\r\n\r\n") else {
                self.receive(connection, buffered: bytes)
                return
            }
            let firstLine = text[..<split.lowerBound].components(separatedBy: "\r\n").first ?? ""
            let parts = firstLine.split(separator: " ")
            let path = parts.count >= 2 ? String(parts[1]) : "/"
            let port = self.listener.port?.rawValue ?? 0
            let response: String
            switch path {
            case "/pending":
                self.pending.withLock { $0 = true }
                return
            case "/video", "/final-video":
                self.videoLoads.withLock { $0 += 1 }
                let body = "<!doctype html><html><head><title>Video</title></head><body><video playsinline webkit-playsinline></video></body></html>"
                response = "HTTP/1.1 200 OK\r\nContent-Type: text/html; charset=utf-8\r\nContent-Length: \(body.utf8.count)\r\nConnection: close\r\n\r\n\(body)"
            case "/hop":
                response = "HTTP/1.1 302 Found\r\nLocation: http://127.0.0.1:\(port)/store-redirect\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
            case "/store-post-redirect":
                response = "HTTP/1.1 307 Temporary Redirect\r\nLocation: itms-appss://apps.apple.com/us/app/test/id1092031003\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
            case "/store-redirect":
                self.storeRedirect.withLock { $0 = true }
                response = "HTTP/1.1 301 Moved Permanently\r\nLocation: itms-appss://apps.apple.com/us/app/test/id1092031003\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
            case "/clip.bin":
                let body = "binary-payload"
                response = "HTTP/1.1 200 OK\r\nContent-Type: application/octet-stream\r\nContent-Disposition: attachment; filename=\"clip.bin\"\r\nContent-Length: \(body.utf8.count)\r\nConnection: close\r\n\r\n\(body)"
            default:
                response = "HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
            }
            connection.send(content: Data(response.utf8), completion: .contentProcessed { _ in
                connection.cancel()
            })
        }
    }
}

@MainActor
private func waitForMediaPolicyCondition(seconds: Double, _ condition: () -> Bool) async throws {
    let limit = Date().addingTimeInterval(seconds)
    while !condition(), Date() < limit { try await Task.sleep(for: .milliseconds(25)) }
    if !condition() {
        throw NSError(domain: "AegisMediaPolicyTests", code: 1, userInfo: [NSLocalizedDescriptionKey: "Condition timed out"])
    }
}

@MainActor
private final class ClearingStoreCoordinator: BrowserHostStoreCoordinating {
    var protectedHost: String?
    var stores: [WKWebsiteDataStore]
    var closed: Set<UUID> = []
    var onClose: (() -> Void)?
    init(stores: [WKWebsiteDataStore]) { self.stores = stores }
    func wouldSwitchStore(tab: BrowserTab, url: URL) -> Bool { false }
    func requiresLocationPrivacy(tab: BrowserTab, host: String) -> Bool { protectedHost == host }
    func dataStoreForMainFrame(tab: BrowserTab, url: URL) -> WKWebsiteDataStore? {
        guard let protectedHost, url.host == protectedHost else { return nil }
        return stores.first
    }
    func mainFrameFailed(tab: BrowserTab, failure: BrowserMainFrameFailure, error: NSError) {}
    func pendingRecoveryInvalidated(tab: BrowserTab) {}
    func tabClosed(_ tab: BrowserTab) { closed.insert(tab.instanceID); stores = []; onClose?() }
    func ordinaryHostStores() -> [WKWebsiteDataStore] { stores }
    func endPrivateSession(scopeID: String) {}
}

@MainActor
private func waitForReviewCondition(_ condition: () -> Bool) async throws {
    let limit = Date().addingTimeInterval(3)
    while !condition(), Date() < limit { try await Task.sleep(for: .milliseconds(10)) }
    if !condition() { throw NSError(domain: "AegisReviewRegression", code: 1, userInfo: [NSLocalizedDescriptionKey: "Synthetic operation did not start"]) }
}
