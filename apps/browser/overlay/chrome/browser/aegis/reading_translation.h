// Copyright 2026 GCSA
#ifndef CHROME_BROWSER_AEGIS_READING_TRANSLATION_H_
#define CHROME_BROWSER_AEGIS_READING_TRANSLATION_H_

#include <memory>

#include "base/callback_list.h"
#include "base/no_destructor.h"
#include "base/supports_user_data.h"
#include "base/time/time.h"
#include "build/build_config.h"
#include "chrome/browser/profiles/profile.h"
#if BUILDFLAG(IS_WIN) || BUILDFLAG(IS_MAC)
#include "chrome/browser/aegis/question_panel.h"
#include "chrome/browser/ui/side_panel/side_panel_registry.h"
#include "chrome/common/webui_url_constants.h"
#endif
#include "chrome/browser/ui/side_panel/side_panel_ui.h"
#include "components/tabs/public/tab_interface.h"
#include "content/public/browser/render_frame_host.h"
#include "content/public/browser/weak_document_ptr.h"
#include "content/public/browser/web_contents.h"
#include "url/gurl.h"

namespace aegis {

inline constexpr int kTranslateInReading = 40315;
inline constexpr int kReadCurrentPage = 40317;
inline constexpr char kPageTranslationPref[] = "aegis.page_translation_method";

inline bool CanTranslateInReading(content::WebContents* contents) {
  if (!contents || !Profile::FromBrowserContext(contents->GetBrowserContext())
                        ->IsRegularProfile()) {
    return false;
  }
  const GURL& url = contents->GetLastCommittedURL();
  return url.SchemeIsHTTPOrHTTPS() && !url.has_username() &&
         !url.has_password() && url.spec().size() <= 8192;
}

// 菜单只授权当前文档一次。侧栏已经打开时立即通知，冷启动时由 ShowUI 消费。
enum class PageAction { kAsk, kTranslate, kRead };

#if BUILDFLAG(IS_WIN) || BUILDFLAG(IS_MAC)
inline SidePanelEntryId PageActionTarget(PageAction action, bool external) {
  if (external || (BUILDFLAG(IS_WIN) && action != PageAction::kAsk)) {
    return SidePanelEntryId::kAegisReading;
  }
  return SidePanelEntryId::kAegisAgent;
}

inline bool PageActionMatchesPanel(PageAction action, bool external,
                                   const GURL& url) {
  const GURL root(chrome::kChromeUIUntrustedAegisAgentURL);
  if (PageActionTarget(action, external) == SidePanelEntryId::kAegisAgent) {
    return url == root;
  }
  return url == root.Resolve(external ? "?view=questions" : "?view=reading");
}
#endif

struct ReadingTranslationRequest final : base::SupportsUserData::Data {
  explicit ReadingTranslationRequest(content::WebContents* contents, PageAction action)
      : action(action),
        document(contents->GetPrimaryMainFrame()->GetWeakDocumentPtr()),
        url(contents->GetLastCommittedURL()),
        expires(base::TimeTicks::Now() + base::Seconds(30)) {}
  const PageAction action;
  content::WeakDocumentPtr document;
  GURL url;
  base::TimeTicks expires;
};

inline auto& PageTranslationRequests() {
  static base::NoDestructor<base::RepeatingCallbackList<void(BrowserWindowInterface*)>>
      requests;
  return *requests;
}

// 菜单构造、启用和执行检查同一接收方。网页本身可读不代表窗口有阅读侧栏。
inline SidePanelEntryId PageActionEntry(PageAction action) {
#if BUILDFLAG(IS_WIN) || BUILDFLAG(IS_MAC)
  return PageActionTarget(action, UsePageQuestionPanel());
#else
  return SidePanelEntryId::kAegisAgent;
#endif
}

inline BrowserWindowInterface* PageActionWindow(content::WebContents* contents,
                                               PageAction action) {
  if (!CanTranslateInReading(contents)) return nullptr;
  auto* tab = tabs::TabInterface::MaybeGetFromContents(contents);
  if (!tab || !tab->IsActivated()) return nullptr;
  auto* browser = tab->GetBrowserWindowInterface();
  if (!browser || !SidePanelUI::From(browser)) return nullptr;
#if BUILDFLAG(IS_WIN) || BUILDFLAG(IS_MAC)
  auto* registry = SidePanelRegistry::From(browser);
  if (!registry || !registry->GetEntryForKey(SidePanelEntryKey(PageActionEntry(action)))) {
    return nullptr;
  }
#endif
  return browser;
}

inline void OpenPageAction(content::WebContents* contents, PageAction action) {
  auto* browser = PageActionWindow(contents, action);
  if (!browser) return;
  contents->SetUserData(&PageTranslationRequests(),
                        std::make_unique<ReadingTranslationRequest>(contents, action));
  SidePanelUI::From(browser)->Show(PageActionEntry(action));
  PageTranslationRequests().Notify(browser);
}

inline void TranslateInReading(content::WebContents* contents) {
  OpenPageAction(contents, PageAction::kTranslate);
}

}  // namespace aegis
#endif  // CHROME_BROWSER_AEGIS_READING_TRANSLATION_H_
