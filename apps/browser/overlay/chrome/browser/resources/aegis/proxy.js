// 代理与额度设置只查询当前会话与套餐（Windows x64 另管理节点）；生命周期随原生设置分区结束。
import { sendWithPromise } from "chrome://resources/js/cr.js";
import { planDetails, proxyPanel, quotaDetails, websiteAccelerationPanel } from "./account_proxy.js";

export function initializeProxy(root, signal) {
  const zh = navigator.language.startsWith("zh");
  const el = (id) => root.querySelector("#" + id);
  const call = (action, input = {}) => sendWithPromise("aegisLinkAccount", action, input);
  const identity = el("identity");
  const plan = el("plan");
  const planStatus = el("planStatus");
  const signedOut = el("signedOut");
  const summary = el("summary");
  const quotaRows = el("quotaRows");
  const usedLabel = el("usedLabel");
  const usedValue = el("usedValue");
  const remainingLabel = el("remainingLabel");
  const remainingValue = el("remainingValue");
  const accountActions = el("accountActions");
  const manageAccount = el("manageAccount");
  const checking = zh ? "正在确认登录状态…" : "Checking sign-in status…";
  const hasProxyNodes = Boolean(el("proxyMode") && el("proxyNodes"));
  const show = hasProxyNodes
    ? proxyPanel(root, signal, call, zh, () => recheckSession(2000))
    : () => {};
  const showWebsiteAccel = websiteAccelerationPanel(root, signal, call, zh);
  const isMacPlatform = Boolean(navigator.platform?.startsWith("Mac"));
  const setSignedOutCopy = (proxyControls) => {
    if (proxyControls === false) {
      el("directTitle").textContent = zh ? "尚未登录 Aegis Link" : "Not signed in to Aegis Link";
      el("directHint").textContent = zh
        ? "登录后可查看套餐状态与流量额度，并使用网站加速服务。"
        : "Sign in to view your plan status and traffic quota, and use website acceleration.";
    } else {
      el("directTitle").textContent = zh ? "当前使用直连" : "Connected directly";
      el("directHint").textContent = zh
        ? "尚未登录。登录后可查看订阅节点，选择代理模式。"
        : "You’re signed out. Sign in to see your subscription nodes and choose a proxy mode.";
    }
  };
  setSignedOutCopy(isMacPlatform ? false : true);
  el("login").textContent = zh ? "登录 Aegis Link" : "Sign in to Aegis Link";
  if (usedLabel) usedLabel.textContent = zh ? "已用流量" : "Used traffic";
  if (remainingLabel) remainingLabel.textContent = zh ? "剩余流量" : "Remaining traffic";
  if (manageAccount) {
    manageAccount.textContent = zh ? "账号管理与退出登录" : "Manage account and sign out";
  }

  let account;
  let pending = false;
  let queued = false;
  let revision = 0;
  let timer;

  function setQuota(details = { used: "—", remaining: "—" }, visible = false) {
    if (!quotaRows) return;
    quotaRows.hidden = !visible;
    if (usedValue) usedValue.textContent = details.used;
    if (remainingValue) remainingValue.textContent = details.remaining;
  }

  function clear() {
    account = undefined;
    identity.textContent = "";
    planStatus.textContent = "";
    plan.textContent = "";
    signedOut.hidden = true;
    summary.hidden = false;
    setQuota(undefined, false);
    if (accountActions) accountActions.hidden = true;
    show(null);
  }

  function schedule(delay) {
    clearTimeout(timer);
    if (!signal.aborted && !document.hidden) timer = setTimeout(refresh, delay);
  }

  // 标签失焦隐藏或节点服务报告换号时，先撤下旧资料，使晚到的回执失效。
  function recheckSession(delay) {
    revision++;
    clear();
    plan.textContent = checking;
    schedule(delay);
  }

  // 原生会话和套餐读取共用一个请求槽；切回标签时合并待执行的核验。
  async function refresh() {
    if (signal.aborted || document.hidden) return;
    if (pending) {
      queued = true;
      return;
    }
    pending = true;
    const request = revision;
    let delay = 60000;
    let verified = false;
    try {
      const user = await call("session");
      if (request !== revision) return;
      if (user.id !== account) clear();
      verified = true;
      account = user.id;
      const proxyControls = user.proxyControls !== false;
      setSignedOutCopy(proxyControls);
      identity.textContent = user.email;
      setQuota(undefined, true);
      if (accountActions) accountActions.hidden = proxyControls;
      show(proxyControls ? user : null);
      showWebsiteAccel(Boolean(user.websiteAcceleration));
      const subscription = await call("subscription", { account });
      if (request !== revision) return;
      const { active, status, details } = planDetails(subscription, zh);
      planStatus.dataset.active = String(active);
      planStatus.textContent = status;
      plan.textContent = details;
      setQuota(quotaDetails(subscription), true);
    } catch (error) {
      if (request !== revision) return;
      if (error === "signin") {
        clear();
        summary.hidden = true;
        signedOut.hidden = false;
        showWebsiteAccel(isMacPlatform);
      } else {
        // 服务不可达与已退出是两种状态。仅已核验的账号可以继续看到占位行或节点控件。
        if (!verified) clear();
        else setQuota(undefined, true);
        planStatus.textContent = "";
        plan.textContent = verified
          ? (zh ? "暂时无法读取套餐，稍后会自动重试。" : "Subscription unavailable. Retrying shortly.")
          : (zh ? "暂时无法确认登录状态，稍后会自动重试。" : "Cannot verify sign-in. Retrying shortly.");
        delay = 10000;
      }
    } finally {
      pending = false;
      if (queued) {
        queued = false;
        schedule(0);
      } else if (request === revision) {
        schedule(delay);
      }
    }
  }

  // 切走原生设置分区时文档仍可见，必须像关闭标签页一样撤销回包和定时器。
  signal.addEventListener("abort", () => {
    revision++;
    clearTimeout(timer);
  }, {once: true});
  document.addEventListener("visibilitychange", () => recheckSession(0), {signal});
  plan.textContent = checking;
  void refresh();
}

if (location.origin === "chrome://aegis" && location.pathname === "/proxy.html") {
  location.replace("chrome://settings/aegisProxy");
}
