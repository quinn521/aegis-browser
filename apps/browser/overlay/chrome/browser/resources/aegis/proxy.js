// 代理与额度设置只查询当前会话与套餐（Windows x64 另管理节点）；生命周期随原生设置分区结束。
import { sendWithPromise } from "chrome://resources/js/cr.js";
import { initializeAccountQuotaCard } from "./account_proxy.js";

export function initializeProxy(root, signal) {
  const lang = document.documentElement.lang || navigator.language || "zh-CN";
  initializeAccountQuotaCard(
    root,
    signal,
    (action, input = {}) => sendWithPromise("aegisLinkAccount", action, input),
    lang,
  );
}

if (location.origin === "chrome://aegis" && location.pathname === "/proxy.html") {
  location.replace("chrome://settings/aegisProxy");
}
