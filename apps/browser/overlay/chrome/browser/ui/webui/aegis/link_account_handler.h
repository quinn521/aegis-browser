// 只向当前普通 Profile 的原生账号页提供固定门户会话、同步集合和本地资料读写。
#ifndef CHROME_BROWSER_UI_WEBUI_AEGIS_LINK_ACCOUNT_HANDLER_H_
#define CHROME_BROWSER_UI_WEBUI_AEGIS_LINK_ACCOUNT_HANDLER_H_
#include <memory>
#include <optional>
#include <string>
#include "base/memory/weak_ptr.h"
#include "base/values.h"
#include "build/build_config.h"
#if !BUILDFLAG(IS_ANDROID)
#include "base/task/cancelable_task_tracker.h"
#include "components/history/core/browser/history_types.h"  // nogncheck
#endif
#include "content/public/browser/web_ui_message_handler.h"
namespace network {
class SimpleURLLoader;
}
class Profile;
class LinkAccountHandler : public content::WebUIMessageHandler {
 public:
  static bool IsQuotaPageAvailable(Profile* profile);
  LinkAccountHandler();
  ~LinkAccountHandler() override;
  void RegisterMessages() override;

 private:
  void OnJavascriptDisallowed() override;
  void Dispatch(const base::ListValue& args);
#if !BUILDFLAG(IS_ANDROID)
  // 查询返回时再次检查当前账号；离开可信页面后撤销未完成的历史读取。
  void HistoryReady(std::string callback,
                    std::string account,
                    base::DictValue input,
                    history::QueryResults rows);
  base::CancelableTaskTracker history_tasks_;
#endif
  void Fetch(std::string callback,
             std::string action,
             std::string path,
             const base::DictValue& input);
  void Received(std::string callback,
                std::string action,
                std::optional<std::string> body);
  std::unique_ptr<network::SimpleURLLoader> request_;
  std::string user_id_;
  std::string csrf_;
  base::WeakPtrFactory<LinkAccountHandler> weak_{this};
};
#endif
