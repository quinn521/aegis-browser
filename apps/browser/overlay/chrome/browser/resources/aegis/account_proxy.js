// 独立代理页只交换模式、节点 ID 和公开状态，凭证与分流由普通 Profile 独占。
export function proxyPanel(root, signal, call, zh, invalidated) {
  const el = (id) => root.querySelector("#" + id);
  const panel = el("proxies");
  const modes = el("proxyMode");
  const choices = el("proxyNodes");
  const status = el("proxyState");
  const hint = el("proxyHint");
  const t = (cn, en) => zh ? cn : en;
  const direct = t("直连", "Direct");
  const auto = new Option(t("自动", "Auto"), "auto");
  const global = new Option(t("全局代理", "Global proxy"), "global");
  modes.replaceChildren(new Option(direct, "direct"), auto, global);
  el("proxyModeLabel").textContent = t("代理模式", "Proxy mode");
  el("proxyNodeLabel").textContent = t("代理节点", "Proxy node");
  hint.textContent = t("账号服务和本地地址直连", "Account services and local addresses connect directly");
  let account, timer, signature;
  let sequence = 0;

  // 工具栏和其他窗口可能随时切换模式。状态刷新不重建未改变的选项。
  function paint(state) {
    const { nodes, mode, node } = state;
    // 核验失败时保留之前的分流范围，允许用户明确退回直连。
    auto.disabled = global.disabled = !nodes.length;
    modes.disabled = !nodes.length && mode === "direct";
    if (modes.value !== mode) modes.value = mode;
    const key = JSON.stringify(nodes);
    if (signature !== key) {
      signature = key;
      // 只更新选项，保留原生选择框用于截断长名称的 selectedcontent。
      choices.options.length = 0;
      for (const item of nodes) choices.add(new Option(item.name, item.id));
      if (!nodes.length) choices.add(new Option(t("暂无可用节点", "No active nodes"), ""));
    }
    if (choices.value !== node) choices.value = node;
    choices.disabled = !nodes.length;
    // 颜色和状态文字依据原生连接结果。只有全局模式需要提示直连例外。
    hint.hidden = mode !== "global";
    status.dataset.state = state.failed ? "error" : state.status;
    if (state.failed) return t("订阅核验失败，稍后会自动重试。", "Subscription verification failed. It will retry automatically.");
    if (state.status === "error") return t("节点连接失败，可切换节点。", "Connection failed. Try another node.");
    if (state.status === "connecting") return t("正在切换连接…", "Switching connection…");
    if (state.loading && !nodes.length) return t("正在读取订阅…", "Loading subscription…");
    if (!nodes.length) return t("暂无可用节点，当前直连。", "No active nodes. Using direct connection.");
    if (mode === "direct") return t("直连 · 预选节点暂不使用", "Direct · Selected node is inactive");
    const label = mode === "auto"
      ? t("已连接 · ", "Connected · ")
      : t("全局代理 · ", "Global proxy · ");
    return label + nodes.find((item) => item.id === node).name;
  }

  // 换号或新选择之后，丢弃先前异步响应。隐藏页面不持续轮询。
  async function update(change = {}) {
    clearTimeout(timer);
    const seq = ++sequence;
    if (!account || document.hidden) return;
    try {
      const state = await call("proxy", { account, ...change });
      if (seq !== sequence) return;
      if (state.account !== account) {
        invalidated();
        return;
      }
      if (!state.nodes) throw Error();
      const text = paint(state);
      if (status.textContent !== text) status.textContent = text;
      timer = setTimeout(update, state.loading || state.status === "connecting" ? 350 : 2000);
    } catch {
      if (seq !== sequence) return;
      reset();
      status.dataset.state = "error";
      status.textContent = t("暂时无法读取代理状态，稍后会自动重试。", "Proxy status is unavailable. Retrying shortly.");
      timer = setTimeout(update, 5000);
    }
  }

  function reset() {
    signature = undefined;
    modes.value = "direct";
    modes.disabled = true;
    choices.options.length = 0;
    choices.disabled = true;
    hint.hidden = true;
    delete status.dataset.state;
    status.textContent = "";
  }
  signal.addEventListener("abort", () => {
    sequence++;
    clearTimeout(timer);
  }, {once: true});
  document.addEventListener("visibilitychange", () => update(), {signal});
  modes.onchange = () => update({ mode: modes.value });
  choices.onchange = () => update({ node: choices.value });
  return (user) => {
    const id = user?.id;
    if (id !== account) reset();
    account = id;
    panel.hidden = !id;
    void update();
  };
}

// macOS 网站加速面板严格屏蔽节点名称、节点选择、延迟测速与出口地址，只读写模式、网络环境、双来源规则与失败关闭恢复动作。
export function websiteAccelerationPanel(root, signal, call, zh) {
  const el = (id) => root.querySelector("#" + id);
  const panel = el("websiteAcceleration");
  const modes = el("accelMode");
  const modeLabel = el("accelModeLabel");
  const autoControls = el("accelAutoControls");
  const regionLabel = el("accelRegionLabel");
  const regionSelect = el("accelRegion");
  const refreshRegion = el("accelRefreshRegion");
  const regionStatus = el("accelRegionStatus");
  const communityTitle = el("ruleCommunityTitle");
  const communityMeta = el("ruleCommunityMeta");
  const communityToggle = el("ruleCommunityEnabled");
  const communityRefresh = el("ruleCommunityRefresh");
  const gcsaTitle = el("ruleGcsaTitle");
  const gcsaMeta = el("ruleGcsaMeta");
  const gcsaToggle = el("ruleGcsaEnabled");
  const gcsaRefresh = el("ruleGcsaRefresh");
  const status = el("accelState");
  const switchManual = el("accelSwitchManual");
  const hint = el("accelHint");
  if (!panel || !modes || !modeLabel || !status || !switchManual || !hint) {
    return () => {};
  }
  const t = (cn, en) => (zh ? cn : en);
  const manualOption = new Option(t("手动（默认）", "Manual (default)"), "manual");
  const autoOption = new Option(t("自动", "Auto"), "auto");
  const globalOption = new Option(t("全局", "Global"), "global");
  modes.replaceChildren(manualOption, autoOption, globalOption);
  modeLabel.textContent = t("网站加速模式", "Website acceleration mode");
  switchManual.textContent = t("切回手动", "Switch to Manual");
  if (regionLabel && regionSelect) {
    regionLabel.textContent = t("网络环境", "Network environment");
    regionSelect.replaceChildren(
      new Option(t("跟随当前网络（推荐）", "Follow current network (Recommended)"), "auto"),
      new Option(t("中国大陆", "Mainland China"), "cn"),
      new Option(t("中国大陆以外", "Outside Mainland China"), "non_cn"),
    );
  }
  if (refreshRegion) refreshRegion.textContent = t("重新检测", "Re-detect");
  if (communityTitle) communityTitle.textContent = t("社区规则（GeoSite 全量跨区）", "Community rules (GeoSite cross-region)");
  if (communityRefresh) communityRefresh.textContent = t("检查更新", "Check update");
  if (gcsaTitle) gcsaTitle.textContent = t("GCSA 门户规则", "GCSA portal rules");
  if (gcsaRefresh) gcsaRefresh.textContent = t("同步规则", "Sync rules");

  let timer;
  let sequence = 0;
  let panelEnabled = false;

  function regionName(region) {
    if (region === "cn") return t("中国大陆", "Mainland China");
    if (region === "non_cn") return t("中国大陆以外", "Outside Mainland China");
    return t("尚未确认", "Unconfirmed");
  }

  function paintAutoControls(state, mode) {
    if (!autoControls) return;
    autoControls.hidden = mode !== "auto";
    if (mode !== "auto") return;
    const regionChoice = ["auto", "cn", "non_cn"].includes(state.regionChoice)
      ? state.regionChoice
      : "auto";
    if (regionSelect && regionSelect.value !== regionChoice) {
      regionSelect.value = regionChoice;
    }
    if (refreshRegion) {
      refreshRegion.hidden = regionChoice !== "auto";
      refreshRegion.disabled = Boolean(state.regionChecking);
    }
    if (regionStatus) {
      if (regionChoice === "auto") {
        regionStatus.textContent = state.regionChecking
          ? t("正在检测当前网络环境…", "Detecting current network environment…")
          : state.effectiveRegion === "cn" || state.effectiveRegion === "non_cn"
            ? t(`当前生效：${regionName(state.effectiveRegion)} · 跨区命中规则时加速，同区保持直连`,
                `Active region: ${regionName(state.effectiveRegion)} · Cross-region hits accelerate, same-region connects directly`)
            : t("未能自动确认网络环境，可点击“重新检测”或手动选择地区。",
                "Could not detect network region automatically. Click Re-detect or choose a region manually.");
      } else {
        regionStatus.textContent = t(
          `手动指定：${regionName(state.effectiveRegion)} · 跨区命中规则时加速，同区保持直连`,
          `Manual region: ${regionName(state.effectiveRegion)} · Cross-region hits accelerate, same-region connects directly`,
        );
      }
    }
    const comm = state.communityRules || {};
    if (communityToggle) communityToggle.checked = comm.enabled !== false;
    if (communityRefresh) communityRefresh.disabled = Boolean(comm.updating);
    if (communityMeta) {
      const parts = [
        typeof comm.count === "number" ? t(`${comm.count} 条规则`, `${comm.count} rules`) : "",
        comm.version ? t(`版本 ${comm.version}`, `v${comm.version}`) : "",
        comm.updatedAt ? comm.updatedAt : "",
        comm.updating ? t("正在更新…", "Updating…") : "",
        comm.updateFailed ? t("更新失败，已保留当前快照", "Update failed; keeping verified snapshot") : "",
      ].filter(Boolean);
      communityMeta.textContent = parts.join(" · ");
    }
    const gcsa = state.gcsaRules || {};
    const gcsaAvailable = Boolean(gcsa.available);
    if (gcsaToggle) {
      gcsaToggle.disabled = !gcsaAvailable;
      gcsaToggle.checked = gcsaAvailable && Boolean(gcsa.enabled);
    }
    if (gcsaRefresh) {
      gcsaRefresh.hidden = !gcsaAvailable;
      gcsaRefresh.disabled = Boolean(gcsa.loading);
    }
    if (gcsaMeta) {
      if (!gcsaAvailable) {
        gcsaMeta.textContent = t("需先登录 Aegis Link · 退出登录后自动停用", "Requires Aegis Link sign-in · Disabled when signed out");
      } else {
        const parts = [
          typeof gcsa.count === "number" && gcsa.count > 0
            ? t(`${gcsa.count} 条规则`, `${gcsa.count} rules`)
            : t("等待门户下发规则", "Awaiting portal rule snapshot"),
          gcsa.version ? gcsa.version : "",
          gcsa.updatedAt ? gcsa.updatedAt : "",
          gcsa.loading ? t("正在同步…", "Syncing…") : "",
        ].filter(Boolean);
        gcsaMeta.textContent = parts.join(" · ");
      }
    }
  }

  function paint(state) {
    const mode = state.mode === "global" || state.mode === "auto" ? state.mode : "manual";
    const autoSupported = state.automaticSupported !== false;
    autoOption.disabled = !autoSupported;
    autoOption.text = autoSupported
      ? t("自动", "Auto")
      : t("自动（即将就绪）", "Auto (coming soon)");
    modes.disabled = state.status === "enterprise_managed";
    if (modes.value !== mode) modes.value = mode;
    switchManual.hidden = !state.offerSwitchToManual;
    paintAutoControls(state, mode);

    if (state.skippedUnsafeReload) {
      hint.textContent = t(
        "含表单或已提交数据的标签页未自动重新加载，请确认后手动刷新。",
        "Tabs with forms or submitted data were not reloaded automatically. Reload them manually when ready.",
      );
    } else {
      hint.textContent = t(
        "可在地址栏盾牌将单个网站设为“使用连接服务”或“使用原有连接”；门户与本地网络地址保持直连。",
        "Use the toolbar shield to set individual sites to Use service or Use original connection. Portal and local network addresses always connect directly.",
      );
    }

    if (state.status === "enterprise_managed") {
      delete status.dataset.state;
      return t(
        "当前受企业代理策略管理 · 网站加速不会覆盖管理员配置",
        "Managed by enterprise proxy policy · Website acceleration will not override administrator settings",
      );
    }
    if (state.status === "region_checking") {
      status.dataset.state = "connecting";
      return t("正在检测网络环境以应用跨区规则…", "Detecting network environment for cross-region rules…");
    }
    if (state.status === "region_unknown") {
      delete status.dataset.state;
      return t(
        "尚未确认网络环境 · 请重新检测或手动选择中国大陆 / 中国大陆以外",
        "Network environment unconfirmed · Re-detect or choose Mainland China / Outside Mainland China manually",
      );
    }
    if (state.status === "no_rules") {
      delete status.dataset.state;
      return t(
        "未启用有效分流规则 · 当前使用原有连接",
        "No automatic rule sources enabled · Using original connection",
      );
    }
    if (state.status === "signed_out") {
      status.dataset.state = "error";
      return mode === "auto"
        ? t(
            "命中规则的网站已暂停连接（未回退直连），未命中网站保持直连 · 请登录 Aegis Link 或切回手动",
            "Matched sites are blocked without direct fallback while unmatched sites connect directly · Sign in to Aegis Link or switch to Manual",
          )
        : t(
            "全局模式已阻断普通连接（未回退直连）· 请登录 Aegis Link 或切回手动",
            "Global mode is blocking regular connections (no direct fallback) · Sign in to Aegis Link or switch to Manual",
          );
    }
    if (state.status === "no_nodes") {
      status.dataset.state = "error";
      return mode === "auto"
        ? t(
            "命中规则的网站已暂停连接（未回退直连）· 当前账号暂无可用额度或服务，请续期或切回手动",
            "Matched sites are blocked (no direct fallback) · No active quota or service. Renew or switch to Manual",
          )
        : t(
            "全局模式已阻断普通连接（未回退直连）· 当前账号暂无可用额度或服务，请续期或切回手动",
            "Global mode is blocking regular connections (no direct fallback) · No active quota or service is available. Renew or switch to Manual",
          );
    }
    if (state.status === "unavailable") {
      status.dataset.state = "error";
      return t(
        "连接服务暂时不可用（未回退直连）· 正在自动恢复，也可切回手动",
        "Connection service is temporarily unavailable (no direct fallback) · Recovering automatically, or switch to Manual",
      );
    }
    if (state.status === "connecting") {
      status.dataset.state = "connecting";
      return t("正在准备连接服务…", "Preparing connection service…");
    }
    if (state.status === "ready") {
      status.dataset.state = "ready";
      return mode === "global"
        ? t("全局加速已就绪 · 服务自动维护连接", "Global acceleration ready · Connection managed automatically")
        : t("自动加速已就绪 · 按跨区与双来源规则智能分流", "Automatic acceleration ready · Routing by cross-region and dual rule sources");
    }
    delete status.dataset.state;
    return t(
      "手动模式 · 默认使用原有连接，可在地址栏盾牌按站点开启连接服务",
      "Manual mode · Uses original connection by default; enable service per site from the toolbar shield",
    );
  }

  async function update(change = {}) {
    clearTimeout(timer);
    const seq = ++sequence;
    if (!panelEnabled || document.hidden) return;
    try {
      const state = await call("websiteAcceleration", change);
      if (seq !== sequence) return;
      if (!state || typeof state.mode !== "string") throw Error();
      panel.hidden = false;
      const text = paint(state);
      if (status.textContent !== text) status.textContent = text;
      const fast = state.status === "connecting" || state.status === "region_checking" ||
        state.communityRules?.updating || state.gcsaRules?.loading;
      timer = setTimeout(update, fast ? 350 : 2500);
    } catch {
      if (seq !== sequence) return;
      status.dataset.state = "error";
      status.textContent = t(
        "暂时无法读取网站加速状态，稍后会自动重试。",
        "Website acceleration status is unavailable. Retrying shortly.",
      );
      timer = setTimeout(update, 5000);
    }
  }

  signal.addEventListener("abort", () => {
    sequence++;
    clearTimeout(timer);
  }, { once: true });
  document.addEventListener("visibilitychange", () => update(), { signal });
  modes.onchange = () => update({ mode: modes.value });
  switchManual.onclick = () => update({ switchToManual: true });
  if (regionSelect) regionSelect.onchange = () => update({ regionChoice: regionSelect.value });
  if (refreshRegion) refreshRegion.onclick = () => update({ refreshRegion: true });
  if (communityToggle) communityToggle.onchange = () => update({ communityEnabled: communityToggle.checked });
  if (communityRefresh) communityRefresh.onclick = () => update({ refreshCommunityRules: true });
  if (gcsaToggle) gcsaToggle.onchange = () => update({ gcsaEnabled: gcsaToggle.checked });
  if (gcsaRefresh) gcsaRefresh.onclick = () => update({ refreshGcsaRules: true });
  return (enabled) => {
    panelEnabled = Boolean(enabled);
    if (!panelEnabled) {
      clearTimeout(timer);
      panel.hidden = true;
      return;
    }
    panel.hidden = false;
    void update();
  };
}

// 节点列表为空不等于套餐失效，套餐名和到期时间以门户返回的当前周期为准。
export function planDetails(summary, zh) {
  if (summary.plan) {
    const end = new Date(summary.end);
    const date = Number.isFinite(end.getTime())
      ? end.toLocaleString(zh ? "zh-CN" : "en", { dateStyle: "medium", timeStyle: "short" })
      : "";
    return {
      active: true,
      status: zh ? "订阅有效" : "Active",
      details: [summary.plan, date && (zh ? date + " 到期" : "Expires " + date)]
        .filter(Boolean).join(" · "),
    };
  }
  let status = zh ? "订阅尚未生效" : "Subscription pending";
  if (summary.state === "expired") status = zh ? "订阅已到期" : "Subscription expired";
  if (summary.state === "no_period") status = zh ? "暂无有效订阅" : "No active subscription";
  return { active: false, status, details: "" };
}

const MAX_UINT128 = (1n << 128n) - 1n;

export function formatQuotaBytes(raw) {
  if (typeof raw !== "string" || !/^(0|[1-9]\d{0,38})$/.test(raw)) return "—";
  const bytes = BigInt(raw);
  if (bytes > MAX_UINT128) return "—";
  let divisor = 1n;
  let unit = "B";
  for (const nextUnit of ["KiB", "MiB", "GiB", "TiB", "PiB", "EiB"]) {
    if (bytes / divisor < 1024n) break;
    divisor *= 1024n;
    unit = nextUnit;
  }
  if (unit === "B") return `${raw} B`;
  const fraction = ((bytes % divisor) * 100n / divisor).toString().padStart(2, "0");
  return `${bytes / divisor}.${fraction} ${unit}`;
}

// 门户尚未补齐流量字段或一致性校验不通过时，已用与剩余流量常驻显示「—」。
export function quotaDetails(summary) {
  const empty = { used: "—", remaining: "—", quota: "—" };
  if (!summary || typeof summary !== "object") return empty;
  const { quotaBytes, usedBytes, remainingBytes } = summary;
  if (typeof quotaBytes !== "string" || typeof usedBytes !== "string" ||
      typeof remainingBytes !== "string" ||
      !/^(0|[1-9]\d{0,38})$/.test(quotaBytes) ||
      !/^(0|[1-9]\d{0,38})$/.test(usedBytes) ||
      !/^(0|[1-9]\d{0,38})$/.test(remainingBytes)) {
    return empty;
  }
  const quota = BigInt(quotaBytes);
  const used = BigInt(usedBytes);
  const remaining = BigInt(remainingBytes);
  if (quota > MAX_UINT128 || used > MAX_UINT128 || remaining > MAX_UINT128) {
    return empty;
  }
  const expected = quota > used ? quota - used : 0n;
  if (remaining !== expected) return empty;
  return {
    used: formatQuotaBytes(usedBytes),
    remaining: formatQuotaBytes(remainingBytes),
    quota: formatQuotaBytes(quotaBytes),
  };
}
