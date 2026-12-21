// 独立代理页只交换模式、节点 ID 和公开状态，凭证与分流由普通 Profile 独占。
export function proxyPanel(root, signal, call, zh, invalidated, traditional = false) {
  const el = (id) => root.querySelector("#" + id);
  const panel = el("proxies");
  const modes = el("proxyMode");
  const choices = el("proxyNodes");
  const status = el("proxyState");
  const hint = el("proxyHint");
  const t = (cn, en, tw) => traditional ? tw : zh ? cn : en;
  const direct = t("直连", "Direct", "直連");
  const auto = new Option(t("自动", "Auto", "自動"), "auto");
  const global = new Option(t("全局代理", "Global proxy", "全域代理"), "global");
  modes.replaceChildren(new Option(direct, "direct"), auto, global);
  el("proxyModeLabel").textContent = t("代理模式", "Proxy mode", "代理模式");
  el("proxyNodeLabel").textContent = t("代理节点", "Proxy node", "代理節點");
  hint.textContent = t("账号服务和本地地址直连", "Account services and local addresses connect directly", "帳號服務和本機位址直連");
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
      if (!nodes.length) choices.add(new Option(t("暂无可用节点", "No active nodes", "暫無可用節點"), ""));
    }
    if (choices.value !== node) choices.value = node;
    choices.disabled = !nodes.length;
    // 颜色和状态文字依据原生连接结果。只有全局模式需要提示直连例外。
    hint.hidden = mode !== "global";
    status.dataset.state = state.failed ? "error" : state.status;
    if (state.failed) return t("订阅核验失败，稍后会自动重试。", "Subscription verification failed. It will retry automatically.", "訂閱驗證失敗，稍後會自動重試。");
    if (state.status === "error") return t("节点连接失败，可切换节点。", "Connection failed. Try another node.", "節點連線失敗，可切換節點。");
    if (state.status === "connecting") return t("正在切换连接…", "Switching connection…", "正在切換連線…");
    if (state.loading && !nodes.length) return t("正在读取订阅…", "Loading subscription…", "正在讀取訂閱…");
    if (!nodes.length) {
      if (mode === "direct" && state.status === "direct")
        return t("暂无可用节点，当前直连。", "No active nodes. Using direct connection.", "暫無可用節點，目前直連。");
      return t("暂无可用节点，尚未确认当前线路。", "No active nodes. Route unconfirmed.", "暫無可用節點，尚未確認目前的線路。");
    }
    if (mode === "direct") return t("直连 · 预选节点暂不使用", "Direct · Selected node is inactive", "直連 · 暫不使用預選節點");
    const selected = nodes.find(item => item.id === node);
    if (!selected || state.status !== "ready") {
      status.dataset.state = "unknown";
      return t("线路尚未确认，请检查所选节点。", "Route unconfirmed. Check the selected node.", "尚未確認線路，請檢查所選節點。");
    }
    const label = mode === "auto"
      ? t("已连接 · ", "Connected · ", "已連線 · ")
      : t("全局代理 · ", "Global proxy · ", "全域代理 · ");
    return label + selected.name;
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
      status.textContent = t("暂时无法读取代理状态，稍后会自动重试。", "Proxy status is unavailable. Retrying shortly.", "暫時無法讀取代理狀態，稍後會自動重試。");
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

// macOS 网站加速面板严格屏蔽节点名称、节点选择、延迟测速与出口地址，只读写模式、网络环境、分流规则（Beta 双来源；DEV/Alpha 额外开放按分类与本地 .txt 导入）与失败关闭恢复动作。
const OVERSEAS_CATEGORIES = [
  ["VIDEO", "视频与直播", "Video & Streaming"],
  ["AI", "AI 工具", "AI Tools"],
  ["WEB", "网页与搜索", "Web & Search"],
  ["SOCIAL", "社交与通讯", "Social & Messaging"],
  ["NEWS", "新闻资讯", "News"],
  ["DEV", "开发与代码", "Development"],
  ["REFERENCE", "百科与学术", "Reference & Research"],
  ["CLOUD", "办公与网盘", "Productivity & Cloud"],
];
const MAINLAND_CATEGORIES = [
  ["DOUBAN", "豆瓣", "Douban"],
  ["MEITUAN", "美团", "Meituan"],
];
const MAX_CUSTOM_RULE_FILE_BYTES = 256 * 1024;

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
  const communityScopeBox = el("ruleCommunityScopeBox");
  const communityScopeLabel = el("ruleCommunityScopeLabel");
  const communityScopeSelect = el("ruleCommunityScope");
  const overseasCategoriesBox = el("ruleOverseasCategories");
  const mainlandCategoriesBox = el("ruleMainlandCategories");
  const gcsaTitle = el("ruleGcsaTitle");
  const gcsaMeta = el("ruleGcsaMeta");
  const gcsaToggle = el("ruleGcsaEnabled");
  const gcsaRefresh = el("ruleGcsaRefresh");
  const customCard = el("ruleCustomCard");
  const customTitle = el("ruleCustomTitle");
  const customMeta = el("ruleCustomMeta");
  const customToggle = el("ruleCustomEnabled");
  const customImportText = el("ruleCustomImportText");
  const customFile = el("ruleCustomFile");
  const customClear = el("ruleCustomClear");
  const customError = el("ruleCustomError");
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
  modes.replaceChildren(manualOption, autoOption);
  modes.disabled = true;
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
  if (communityScopeLabel && communityScopeSelect) {
    communityScopeLabel.textContent = t("社区加速范围", "Community scope");
    communityScopeSelect.replaceChildren(
      new Option(t("全量跨区规则", "All cross-region rules"), "all"),
      new Option(t("按分类选择", "By category"), "categories"),
    );
  }
  for (const [id, cn, en] of OVERSEAS_CATEGORIES) {
    const labelEl = el("catLabelOverseas" + id);
    if (labelEl) labelEl.textContent = t(cn, en);
  }
  for (const [id, cn, en] of MAINLAND_CATEGORIES) {
    const labelEl = el("catLabelMainland" + id);
    if (labelEl) labelEl.textContent = t(cn, en);
  }
  if (gcsaTitle) gcsaTitle.textContent = t("GCSA 门户规则", "GCSA portal rules");
  if (gcsaRefresh) gcsaRefresh.textContent = t("同步规则", "Sync rules");
  if (customTitle) customTitle.textContent = t("自己导入（本地 .txt 规则）", "Custom import (Local .txt rules)");
  if (customImportText) customImportText.textContent = t("导入 .txt", "Import .txt");
  if (customClear) customClear.textContent = t("清除", "Clear");

  let timer;
  let sequence = 0;
  let panelEnabled = false;
  let pendingLocal = 0;
  let refreshQueued = false;
  let localFileError = "";

  function regionName(region) {
    if (region === "cn") return t("中国大陆", "Mainland China");
    if (region === "non_cn") return t("中国大陆以外", "Outside Mainland China");
    return t("尚未确认", "Unconfirmed");
  }

  function formatCustomError(code, line) {
    const where = line > 0 ? t(`（第 ${line} 行）`, ` (line ${line})`) : "";
    if (code === "too_large") {
      return t("导入失败：文件大小超过 256 KiB 上限，整批未生效。", "Import failed: file exceeds 256 KiB limit; batch rejected.");
    }
    if (code === "too_many_entries") {
      return t(`导入失败${where}：有效规则超过 2048 条上限，整批未生效。`, `Import failed${where}: exceeds 2048-rule limit; batch rejected.`);
    }
    if (code === "duplicate_entry") {
      return t(`导入失败${where}：存在重复规则条目，整批未生效。`, `Import failed${where}: duplicate rule entry; batch rejected.`);
    }
    if (code === "empty") {
      return t("导入失败：未找到有效规则行（仅含空白或 # 注释），整批未生效。", "Import failed: no active rule lines found; batch rejected.");
    }
    if (code === "invalid_char") {
      return t(`导入失败${where}：包含非法控制字符或分隔符，整批未生效。`, `Import failed${where}: invalid characters; batch rejected.`);
    }
    if (code) {
      return t(
        `导入失败${where}：语法或域名不合法（需为 +域名 / =精确代理 / -域名 / !精确直连），整批未生效。`,
        `Import failed${where}: invalid syntax or domain (+domain / =exact / -domain / !exact); whole batch rejected.`,
      );
    }
    return "";
  }

  function paintAutoControls(state, mode) {
    if (!autoControls) return;
    autoControls.hidden = mode !== "auto";
    if (mode !== "auto") return;
    const devAlpha = state.devAlphaExtensions === true;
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
    const commEnabled = comm.enabled !== false;
    const commScope = devAlpha && comm.scope === "categories" ? "categories" : "all";
    if (communityTitle) {
      communityTitle.textContent = devAlpha && commScope === "categories"
        ? t("社区规则（GeoSite 按分类）", "Community rules (GeoSite by category)")
        : t("社区规则（GeoSite 全量跨区）", "Community rules (GeoSite cross-region)");
    }
    if (communityToggle) communityToggle.checked = commEnabled;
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
    if (communityScopeBox) {
      communityScopeBox.hidden = !devAlpha || !commEnabled;
      if (devAlpha && commEnabled) {
        if (communityScopeSelect && communityScopeSelect.value !== commScope) {
          communityScopeSelect.value = commScope;
        }
        const ovSet = new Set(Array.isArray(comm.overseasCategories) ? comm.overseasCategories : []);
        const cnSet = new Set(Array.isArray(comm.mainlandCategories) ? comm.mainlandCategories : []);
        for (const [id] of OVERSEAS_CATEGORIES) {
          const box = el("catOverseas" + id);
          if (box) box.checked = ovSet.has(id);
        }
        for (const [id] of MAINLAND_CATEGORIES) {
          const box = el("catMainland" + id);
          if (box) box.checked = cnSet.has(id);
        }
        const showCats = commScope === "categories";
        if (overseasCategoriesBox) {
          overseasCategoriesBox.hidden = !showCats || state.effectiveRegion === "non_cn";
        }
        if (mainlandCategoriesBox) {
          mainlandCategoriesBox.hidden = !showCats || state.effectiveRegion === "cn";
        }
      } else {
        if (overseasCategoriesBox) overseasCategoriesBox.hidden = true;
        if (mainlandCategoriesBox) mainlandCategoriesBox.hidden = true;
      }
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

    if (customCard) {
      customCard.hidden = !devAlpha;
      if (devAlpha) {
        const custom = state.customRules || {};
        const hasSnap = Boolean(custom.hasSnapshot);
        if (customToggle) {
          customToggle.disabled = !hasSnap;
          customToggle.checked = hasSnap && Boolean(custom.enabled);
        }
        if (customClear) {
          customClear.hidden = !hasSnap;
        }
        if (customMeta) {
          if (!hasSnap) {
            customMeta.textContent = t(
              "支持 +域名 / =精确代理 / -域名 / !精确直连（# 注释，最多 2048 条）· 仅存本机不上传，优先级高于社区与 GCSA",
              "Supports +domain / =exact / -domain / !exact (# comments, max 2048) · Stored locally only, overrides Community & GCSA",
            );
          } else {
            const parts = [
              typeof custom.count === "number" ? t(`${custom.count} 条规则`, `${custom.count} rules`) : "",
              custom.fileName ? custom.fileName : "",
              custom.version ? custom.version : "",
              custom.updatedAt ? custom.updatedAt : "",
              t("仅存本机", "Local only"),
            ].filter(Boolean);
            customMeta.textContent = parts.join(" · ");
          }
        }
        if (customError) {
          const errText = localFileError || formatCustomError(custom.errorCode, Number(custom.errorLine) || 0);
          customError.hidden = !errText;
          customError.textContent = errText;
        }
      }
    }
  }

  function paint(state) {
    const globalAdmitted = state.globalModeAdmitted === true;
    const expectedOptions = globalAdmitted
      ? [manualOption, autoOption, globalOption]
      : [manualOption, autoOption];
    if (modes.options.length !== expectedOptions.length ||
        Array.from(modes.options).some((opt, idx) => opt !== expectedOptions[idx])) {
      modes.replaceChildren(...expectedOptions);
    }
    const mode = (state.mode === "global" && globalAdmitted) || state.mode === "auto"
      ? state.mode
      : "manual";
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

  async function update(change = {}, initial = false) {
    clearTimeout(timer);
    if (signal.aborted || !panelEnabled || document.hidden) {
      sequence++;
      return;
    }
    const priority = initial || Object.keys(change).length > 0;
    // 首次读取决定设置页何时可用。会话核验和轮询须等它及本地写入完成后再重读。
    if (!priority && pendingLocal) {
      refreshQueued = true;
      return;
    }
    const seq = ++sequence;
    if (priority) pendingLocal++;
    try {
      const state = await call("websiteAcceleration", change);
      if (seq !== sequence) return;
      if (!["manual", "auto", "global"].includes(state?.mode)) throw Error();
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
    } finally {
      if (priority && --pendingLocal === 0 && refreshQueued) {
        refreshQueued = false;
        void update();
      }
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
  if (communityScopeSelect) {
    communityScopeSelect.onchange = () => update({ communityScope: communityScopeSelect.value });
  }
  const collectCategories = (defs, prefix) => {
    const selected = [];
    for (const [id] of defs) {
      const box = el(prefix + id);
      if (box?.checked) selected.push(id);
    }
    return selected;
  };
  for (const [id] of OVERSEAS_CATEGORIES) {
    const box = el("catOverseas" + id);
    if (box) {
      box.onchange = () => update({ overseasCategories: collectCategories(OVERSEAS_CATEGORIES, "catOverseas") });
    }
  }
  for (const [id] of MAINLAND_CATEGORIES) {
    const box = el("catMainland" + id);
    if (box) {
      box.onchange = () => update({ mainlandCategories: collectCategories(MAINLAND_CATEGORIES, "catMainland") });
    }
  }
  if (gcsaToggle) gcsaToggle.onchange = () => update({ gcsaEnabled: gcsaToggle.checked });
  if (gcsaRefresh) gcsaRefresh.onclick = () => update({ refreshGcsaRules: true });
  if (customToggle) customToggle.onchange = () => update({ customRulesEnabled: customToggle.checked });
  if (customClear) {
    customClear.onclick = () => {
      localFileError = "";
      void update({ clearCustomRules: true });
    };
  }
  if (customFile) {
    customFile.onchange = async () => {
      const file = customFile.files?.[0];
      customFile.value = "";
      if (!file) return;
      if (file.size > MAX_CUSTOM_RULE_FILE_BYTES) {
        localFileError = formatCustomError("too_large", 0);
        if (customError) {
          customError.hidden = false;
          customError.textContent = localFileError;
        }
        return;
      }
      localFileError = "";
      const content = await file.text();
      await update({ importCustomRules: { fileName: file.name, content } });
    };
  }
  return (enabled) => {
    const initial = !panelEnabled;
    panelEnabled = Boolean(enabled);
    if (!panelEnabled) {
      sequence++;
      clearTimeout(timer);
      refreshQueued = false;
      panel.hidden = true;
      return;
    }
    panel.hidden = false;
    return update({}, initial);
  };
}

// 节点列表为空不等于套餐失效，套餐名和到期时间以门户返回的当前周期为准。
export function planDetails(summary, zh, traditional = false) {
  if (summary.plan) {
    const end = new Date(summary.end);
    const date = Number.isFinite(end.getTime())
      ? end.toLocaleString(traditional ? "zh-TW" : zh ? "zh-CN" : "en", { dateStyle: "medium", timeStyle: "short" })
      : "";
    return {
      active: true,
      status: traditional ? "訂閱有效" : zh ? "订阅有效" : "Active",
      details: [summary.plan, date && (zh ? date + " 到期" : "Expires " + date)]
        .filter(Boolean).join(" · "),
    };
  }
  let status = traditional ? "訂閱尚未生效" : zh ? "订阅尚未生效" : "Subscription pending";
  if (summary.state === "expired") status = traditional ? "訂閱已到期" : zh ? "订阅已到期" : "Subscription expired";
  if (summary.state === "no_period") status = traditional ? "暫無有效訂閱" : zh ? "暂无有效订阅" : "No active subscription";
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

// 统一驱动桌面代理/额度分区与 Android 原生设置「账号与额度」卡片：
// 常驻展示已用流量与剩余流量（缺失或不一致回退「—」），非 Windows x64 绝不暴露任何节点控件。
export function initializeAccountQuotaCard(root, signal, call, language = "zh-CN", setSigninRequired) {
  const lang = typeof language === "string" && language ? language : "zh-CN";
  const zh = /^zh/i.test(lang);
  const isTraditional = /^zh[-_](?:TW|HK|MO|Hant)/i.test(lang);
  const text = (cn, en, tw = cn) => (!zh ? en : isTraditional ? tw : cn);
  const el = (id) => root.querySelector("#" + id);
  const identity = el("identity");
  const plan = el("plan");
  const planStatus = el("planStatus");
  const signedOut = el("signedOut");
  const summary = el("summary") || root.querySelector(".summary");
  const quotaRows = el("quotaRows");
  const usedLabel = el("usedLabel");
  const usedValue = el("usedValue");
  const remainingLabel = el("remainingLabel");
  const remainingValue = el("remainingValue");
  const accountActions = el("accountActions");
  const manageAccount = el("manageAccount");
  const signOut = el("signOut");
  const login = el("login");
  const checking = text(
    "正在确认登录状态…",
    "Checking sign-in status…",
    "正在確認登入狀態…",
  );
  const hasProxyNodes = Boolean(el("proxyMode") && el("proxyNodes"));
  const hasWebsiteAccelPanel = Boolean(el("websiteAcceleration"));
  const isMacPlatform = Boolean(globalThis.navigator?.platform?.startsWith("Mac"));
  const signedOutWebsiteAccel = hasWebsiteAccelPanel && isMacPlatform;
  const show = hasProxyNodes
    ? proxyPanel(root, signal, call, zh, () => recheckSession(2000), isTraditional)
    : () => {};
  const setWebsiteAccel = websiteAccelerationPanel(root, signal, call, zh);
  let localEnabled = false;
  function showWebsiteAccel(enabled, sessionChanged = false) {
    if (signedOutWebsiteAccel && enabled && localEnabled && !sessionChanged) return;
    localEnabled = enabled;
    return setWebsiteAccel(enabled);
  }

  const setSignedOutCopy = (proxyControls) => {
    if (!signedOut) return;
    if (proxyControls === false) {
      el("directTitle").textContent = text(
        "尚未登录 Aegis Link",
        "Not signed in to Aegis Link",
        "尚未登入 Aegis Link",
      );
      el("directHint").textContent = hasWebsiteAccelPanel
        ? text(
            "登录后可查看套餐状态与流量额度，并使用网站加速服务。",
            "Sign in to view your plan status and traffic quota, and use website acceleration.",
            "登入後可檢視方案狀態與流量額度，並使用網站加速服務。",
          )
        : text(
            "登录后可查看当前账号的套餐状态与流量额度。",
            "Sign in to view your account plan status and traffic quota.",
            "登入後可檢視目前帳號的方案狀態與流量額度。",
          );
    } else {
      el("directTitle").textContent = text(
        "当前使用直连",
        "Connected directly",
        "目前使用直連",
      );
      el("directHint").textContent = text(
        "尚未登录。登录后可查看订阅节点，选择代理模式。",
        "You’re signed out. Sign in to see your subscription nodes and choose a proxy mode.",
        "尚未登入。登入後可檢視訂閱節點，選擇代理模式。",
      );
    }
  };
  setSignedOutCopy(hasProxyNodes && !isMacPlatform);
  if (login) {
    login.textContent = text(
      "登录 Aegis Link",
      "Sign in to Aegis Link",
      "登入 Aegis Link",
    );
    if (login.tagName === "BUTTON") {
      login.onclick = () => {
        void call("login", {}).catch(() => {});
      };
    }
  }
  if (usedLabel) {
    usedLabel.textContent = text("已用流量", "Used traffic", "已用流量");
  }
  if (remainingLabel) {
    remainingLabel.textContent = text(
      "剩余流量",
      "Remaining traffic",
      "剩餘流量",
    );
  }
  if (manageAccount) {
    manageAccount.textContent = text(
      "账号管理与退出登录",
      "Manage account and sign out",
      "帳號管理與登出",
    );
  }
  if (signOut) {
    signOut.textContent = text("退出登录", "Sign out", "登出");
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
    delete planStatus.dataset.active;
    plan.textContent = "";
    if (signedOut) signedOut.hidden = true;
    summary.hidden = false;
    setQuota(undefined, false);
    if (accountActions) accountActions.hidden = true;
    show(null);
  }

  function showSignedOut() {
    clear();
    setSigninRequired?.(true);
    root.hidden = Boolean(setSigninRequired && !signedOutWebsiteAccel);
    summary.hidden = true;
    if (signedOut) signedOut.hidden = false;
    showWebsiteAccel(signedOutWebsiteAccel, true);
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

  if (signOut) {
    signOut.onclick = async () => {
      if (!account || signOut.disabled) return;
      const targetAccount = account;
      signOut.disabled = true;
      try {
        await call("logout", { account: targetAccount });
        if (signal.aborted) return;
        revision++;
        clearTimeout(timer);
        showSignedOut();
      } catch (error) {
        if (signal.aborted) return;
        if (error === "signin") {
          revision++;
          clearTimeout(timer);
          showSignedOut();
        } else {
          plan.textContent = text(
            "退出登录失败，请检查网络后重试。",
            "Sign-out failed. Check your connection and retry.",
            "登出失敗，請檢查網路後重試。",
          );
        }
      } finally {
        signOut.disabled = false;
      }
    };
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
      const changed = user.id !== account;
      if (changed) clear();
      verified = true;
      setSigninRequired?.(false);
      root.hidden = false;
      account = user.id;
      const proxyControls = user.proxyControls !== false;
      setSignedOutCopy(proxyControls);
      identity.textContent = user.email;
      setQuota(undefined, true);
      if (accountActions) accountActions.hidden = proxyControls;
      show(proxyControls ? user : null);
      showWebsiteAccel(Boolean(user.websiteAcceleration), changed);
      const subscription = await call("subscription", { account });
      if (request !== revision) return;
      const { active, status, details } = planDetails(subscription, zh, isTraditional);
      planStatus.dataset.active = String(active);
      planStatus.textContent = status;
      plan.textContent = details;
      setQuota(quotaDetails(subscription), true);
    } catch (error) {
      if (request !== revision) return;
      if (error === "signin" && !verified) {
        showSignedOut();
      } else if (error === "signin") {
        // A subscription response can lose its account binding after a valid session.
        // Confirm the new session before showing the sign-in action.
        clear();
        if (signedOutWebsiteAccel) showWebsiteAccel(true, true);
        plan.textContent = checking;
        delay = 10000;
      } else {
        setSigninRequired?.(false);
        root.hidden = false;
        // 服务不可达与已退出是两种状态。仅已核验的账号可以继续看到占位行或节点控件。
        if (!verified) {
          clear();
          if (signedOutWebsiteAccel) showWebsiteAccel(true);
        } else {
          setQuota(undefined, true);
        }
        planStatus.textContent = "";
        plan.textContent = verified
          ? text(
              "暂时无法读取套餐，稍后会自动重试。",
              "Subscription unavailable. Retrying shortly.",
              "暫時無法讀取方案，稍後會自動重試。",
            )
          : text(
              "暂时无法确认登录状态，稍后会自动重试。",
              "Cannot verify sign-in. Retrying shortly.",
              "暫時無法確認登入狀態，稍後會自動重試。",
            );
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
  if (signal.aborted) return Promise.resolve();
  if (signedOutWebsiteAccel) {
    // 设置页等待首次本地读取后解除 inert。重新进入时先清除上次会话。
    clear();
    root.hidden = false;
    plan.textContent = checking;
    const localReady = showWebsiteAccel(true);
    void refresh();
    return localReady;
  }
  plan.textContent = checking;
  return refresh();
}
