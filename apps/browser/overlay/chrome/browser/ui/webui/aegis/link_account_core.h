// Copyright 2026 GCSA
// 无 UI 的门户会话、额度摘要与订阅节点目录核验核心。
// 节点配置与凭据仅留存在浏览器进程内，绝不跨越 WebUI 边界向前端公开。
#ifndef CHROME_BROWSER_UI_WEBUI_AEGIS_LINK_ACCOUNT_CORE_H_
#define CHROME_BROWSER_UI_WEBUI_AEGIS_LINK_ACCOUNT_CORE_H_

#include <cstdint>
#include <string>
#include <vector>

#include "base/callback_list.h"
#include "base/functional/callback_forward.h"
#include "base/values.h"
#include "components/aegis_access/access_automatic_rule_engine.h"
#include "components/aegis_access/access_link_portal_contract.h"

class Profile;

namespace aegis::link {

struct AccountCatalogSnapshot {
  std::string account_id;
  uint64_t generation = 0;
  bool loading = false;
  bool failed = false;
  // True when an explicit sign-out, cookie deletion, or 401/403/invalid
  // /api/v1/auth/session response confirmed there is no authorized session.
  // False on initial cold start while session verification has not settled.
  bool session_revoked = false;
  std::vector<aegis_access::ValidatedPortalProxyNode> nodes;
};

// 当前构建与普通 Profile 是否允许启用账号额度与托管节点源（限定 DEV/Alpha/Beta）。
bool IsAccountAccelerationAdmitted(Profile* profile);

// 仅接受门户 /api/v1/auth/session 核验通过的账号 ID；空串或渠道不满足时立即撤销。
void SetAccountCoreSession(Profile* profile, const std::string& account);

// 返回当前普通 Profile 已绑定的核验账号 ID（未登录或已撤销时为空串）。
std::string GetAccountCoreAccount(Profile* profile);

// 仅供原生节点调度器读取当前已校验的服务端顺序节点快照，不暴露给 WebUI。
AccountCatalogSnapshot GetAccountCatalogSnapshot(Profile* profile);

// 仅供原生自动分流器读取当前已登录账号通过 v1-<sha256> 校验的 GCSA 门户规则集；
// 未登录、退出或 Cookie 撤销时立即返回 std::nullopt。
std::optional<aegis_access::GcsaPortalRuleSnapshot>
GetAccountGcsaRulesSnapshot(Profile* profile);
bool IsAccountGcsaRulesLoading(Profile* profile);
void RequestAccountGcsaRulesRefresh(Profile* profile);
void SetAccountGcsaRulesForTesting(
    Profile* profile,
    std::optional<aegis_access::GcsaPortalRuleSnapshot> rules);

// 监听账号切换、退出、Cookie 撤销及节点目录刷新事件（供 M-A2 隐藏调度器订阅）。
base::CallbackListSubscription AddAccountCatalogObserver(
    Profile* profile,
    base::RepeatingClosure observer);

// 浏览器冷启动恢复时静默向固定门户核验第一方会话；有效则绑定账号并拉取目录，
// 401/403 或未登录则撤销本地账号态。
void RefreshAccountSession(Profile* profile);

// 从门户 /api/v1/me/subscription 的 data 字段提取只读套餐状态、到期时间与
// 经一致性校验的十进制流量计数（缺失或不一致时省略流量字段，前端显示「—」）。
base::DictValue BuildPortalSubscriptionSummary(const base::DictValue& data);

}  // namespace aegis::link

#endif  // CHROME_BROWSER_UI_WEBUI_AEGIS_LINK_ACCOUNT_CORE_H_
