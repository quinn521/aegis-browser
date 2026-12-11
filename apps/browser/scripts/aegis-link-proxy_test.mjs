// 代理页只选择普通资料的模式，不能创建网站规则或把旧会话结果带给新用户。
import assert from "node:assert/strict";
import { test } from "node:test";
import {
  formatQuotaBytes,
  initializeAccountQuotaCard,
  planDetails,
  proxyPanel,
  quotaDetails,
  websiteAccelerationPanel,
} from "../overlay/chrome/browser/resources/aegis/account_proxy.js";

test("节点与模式独立写入，失去订阅和换号会移除旧节点", async (t) => {
  const fields = new Map(
    ["proxies", "proxyMode", "proxyNodes", "proxyState", "proxyLabel", "proxyModeLabel", "proxyNodeLabel", "proxyHint"].map(
      (id) => [id, { dataset: {} }],
    ),
  );
  const select = fields.get("proxyNodes");
  const modes = fields.get("proxyMode");
  for (const field of [select, modes]) {
    field.options = [];
    field.replaceChildren = (...options) => {
      field.options = options;
      field.value = options[0]?.value ?? "";
    };
    field.add = (option) => field.options.push(option);
  }
  globalThis.document = { addEventListener() {} };
  globalThis.Option = class {
    constructor(text, value) {
      Object.assign(this, { text, value });
    }
  };
  const requests = [];
  // 设置路由向代理面板提供当前分区和卸载信号，覆盖同一份生产契约。
  const root = { querySelector: (selector) => fields.get(selector.slice(1)) };
  const lifecycle = new AbortController();
  const panel = proxyPanel(root, lifecycle.signal, (method, input) => {
    assert.equal(method, "proxy");
    const { promise, resolve } = Promise.withResolvers();
    requests.push({ input, resolve });
    return promise;
  }, true, () => panel(null));
  t.after(() => {
    lifecycle.abort();
    delete globalThis.document;
    delete globalThis.Option;
  });
  const answer = async (data) => {
    const { input, resolve } = requests.shift();
    resolve({ account: input.account, ...data });
    await Promise.resolve();
    return input;
  };
  const empty = { mode: "direct", node: "", nodes: [], status: "direct" };
  const granted = {
    mode: "auto",
    node: "@node:a",
    nodes: [
      { name: "入口 A", id: "@node:a" },
      { name: "入口 B", id: "@node:b" },
    ],
    status: "ready",
  };

  panel({ id: "first" });
  await answer(empty);
  assert.equal(select.disabled, true);
  assert.equal(modes.value, "direct");
  panel({ id: "first" });
  await answer(granted);
  assert.deepEqual(modes.options.map((item) => item.value), ["direct", "auto", "global"]);
  assert.deepEqual(select.options.map((item) => item.value), ["@node:a", "@node:b"]);
  assert.equal(modes.value, "auto");
  // 自动只显示名称，直连例外仅在全局模式下出现。
  assert.equal(modes.options[1].text, "自动");
  assert.equal(fields.get("proxyHint").hidden, true);
  assert.equal(select.value, "@node:a");

  // 代理页只发送被修改的维度，不能意外覆盖工具栏或另一窗口的最新选择。
  select.value = "@node:b";
  select.onchange();
  const switched = { ...granted, node: "@node:b" };
  assert.deepEqual(await answer(switched), { account: "first", node: "@node:b" });
  assert.equal(modes.value, "auto");
  assert.match(fields.get("proxyState").textContent, /已连接 · 入口 B/);
  assert.equal(fields.get("proxyState").dataset.state, "ready");
  modes.value = "global";
  modes.onchange();
  assert.deepEqual(await answer({ ...switched, mode: "global" }), {
    account: "first", mode: "global",
  });
  assert.equal(select.value, "@node:b");
  assert.match(fields.get("proxyState").textContent, /全局代理 · 入口 B/);
  assert.equal(fields.get("proxyHint").hidden, false);

  // 暂时失去核验时不可冒称直连，但用户仍可主动选择直连。
  panel({ id: "first" });
  await answer({ ...empty, mode: "global", failed: true, status: "error" });
  assert.match(fields.get("proxyState").textContent, /核验失败/);
  assert.equal(fields.get("proxyState").dataset.state, "error");
  assert.equal(modes.value, "global");
  assert.equal(modes.disabled, false);
  assert.equal(select.disabled, true);
  panel({ id: "first" });
  await answer(empty);
  assert.equal(modes.value, "direct");
  assert.equal(select.value, "");

  panel({ id: "first" });
  panel({ id: "second" });
  await answer(granted);
  assert.equal(select.options.length, 0);
  await answer(empty);
  panel({ id: "second" });
  await answer({ ...empty, account: "another" });
  assert.equal(fields.get("proxies").hidden, true);
});

// 在线节点可能因时钟、版本或协议不满足条件而暂时不可用，不能误报套餐过期。
test("独立显示当前套餐和节点可用性", () => {
  const result = planDetails({
    state: "nodes_unavailable", plan: "开发套餐", end: "2026-12-15T05:54:31Z",
  }, true);
  assert.equal(result.status, "订阅有效");
  assert.equal(result.active, true);
  assert.match(result.details, /开发套餐 · .*到期/);
  assert.deepEqual(planDetails({ state: "expired" }, true), {
    active: false, status: "订阅已到期", details: "",
  });
  assert.equal(planDetails({ state: "no_period" }, true).status, "暂无有效订阅");
});

test("已用与剩余流量常驻展示：门户缺省或不一致时回退占位符，大整数精确换算", () => {
  assert.deepEqual(quotaDetails({ state: "active", plan: "Pro" }), {
    used: "—",
    remaining: "—",
    quota: "—",
  });
  assert.deepEqual(
    quotaDetails({
      quotaBytes: "107374182400",
      usedBytes: "1073741824",
      remainingBytes: "106300440576",
    }),
    {
      used: "1.00 GiB",
      remaining: "99.00 GiB",
      quota: "100.00 GiB",
    },
  );
  // 超出 Number.MAX_SAFE_INTEGER 的精确十进制计数。
  assert.deepEqual(
    quotaDetails({
      quotaBytes: "9007199254741037",
      usedBytes: "9007199254740997",
      remainingBytes: "40",
    }),
    {
      used: "8.00 PiB",
      remaining: "40 B",
      quota: "8.00 PiB",
    },
  );
  // 超额耗尽时剩余为 0。
  assert.deepEqual(
    quotaDetails({
      quotaBytes: "1024",
      usedBytes: "2048",
      remainingBytes: "0",
    }),
    {
      used: "2.00 KiB",
      remaining: "0 B",
      quota: "1.00 KiB",
    },
  );
  // remaining != max(0, quota - used) 或非规范十进制一律整组丢弃显示「—」。
  for (const invalid of [
    { quotaBytes: "100", usedBytes: "20", remainingBytes: "79" },
    { quotaBytes: "0100", usedBytes: "20", remainingBytes: "80" },
    { quotaBytes: "100", usedBytes: "-1", remainingBytes: "101" },
    { quotaBytes: "100", usedBytes: "20" },
  ]) {
    assert.deepEqual(quotaDetails(invalid), {
      used: "—",
      remaining: "—",
      quota: "—",
    });
  }
  assert.equal(formatQuotaBytes("0"), "0 B");
  assert.equal(formatQuotaBytes(null), "—");
});

test("macOS 网站加速面板：支持手动/自动/全局、网络环境与社区/GCSA 双来源规则，屏蔽节点信息", async (t) => {
  const fields = new Map(
    [
      "websiteAcceleration",
      "accelMode",
      "accelModeLabel",
      "accelAutoControls",
      "accelRegionLabel",
      "accelRegion",
      "accelRefreshRegion",
      "accelRegionStatus",
      "ruleCommunityTitle",
      "ruleCommunityMeta",
      "ruleCommunityEnabled",
      "ruleCommunityRefresh",
      "ruleGcsaTitle",
      "ruleGcsaMeta",
      "ruleGcsaEnabled",
      "ruleGcsaRefresh",
      "accelState",
      "accelSwitchManual",
      "accelHint",
    ].map((id) => [id, { dataset: {}, hidden: id === "websiteAcceleration" || id === "accelAutoControls" }]),
  );
  const modes = fields.get("accelMode");
  const regionSelect = fields.get("accelRegion");
  for (const sel of [modes, regionSelect]) {
    sel.options = [];
    sel.replaceChildren = (...options) => {
      sel.options = options;
      sel.value = options[0]?.value ?? "";
    };
  }
  globalThis.document = { addEventListener() {}, hidden: false };
  globalThis.Option = class {
    constructor(text, value) {
      Object.assign(this, { text, value, disabled: false });
    }
  };
  const requests = [];
  const root = { querySelector: (selector) => fields.get(selector.slice(1)) };
  const lifecycle = new AbortController();
  const panel = websiteAccelerationPanel(root, lifecycle.signal, (method, input) => {
    assert.equal(method, "websiteAcceleration");
    const { promise, resolve } = Promise.withResolvers();
    requests.push({ input, resolve });
    return promise;
  }, true);
  t.after(() => {
    lifecycle.abort();
    delete globalThis.document;
    delete globalThis.Option;
  });
  const answer = async (data) => {
    const { input, resolve } = requests.shift();
    resolve(data);
    await Promise.resolve();
    return input;
  };

  panel(true);
  assert.deepEqual(await answer({
    account: "acct-1",
    mode: "manual",
    automaticSupported: true,
    status: "manual",
    failClosed: false,
    offerSwitchToManual: false,
    skippedUnsafeReload: false,
  }), {});
  assert.equal(fields.get("websiteAcceleration").hidden, false);
  assert.equal(fields.get("accelAutoControls").hidden, true);
  assert.deepEqual(modes.options.map((o) => o.value), ["manual", "auto", "global"]);
  assert.equal(modes.options[1].disabled, false);

  // 切换到自动模式：展示网络环境与 社区 / GCSA 双来源规则统计，不暴露任何节点信息或分类/导入控件。
  modes.value = "auto";
  modes.onchange();
  assert.deepEqual(await answer({
    account: "acct-1",
    mode: "auto",
    automaticSupported: true,
    status: "ready",
    failClosed: false,
    offerSwitchToManual: false,
    skippedUnsafeReload: false,
    regionChoice: "auto",
    effectiveRegion: "cn",
    regionChecking: false,
    communityRules: { enabled: true, count: 4474, version: "20261128011702", updatedAt: "2026-11-28T01:18:08Z" },
    gcsaRules: { enabled: true, available: true, count: 128, version: "v1-93cffbff", updatedAt: "2026-12-08T01:00:00Z" },
  }), { mode: "auto" });
  assert.equal(fields.get("accelAutoControls").hidden, false);
  assert.match(fields.get("accelRegionStatus").textContent, /中国大陆/);
  assert.match(fields.get("ruleCommunityMeta").textContent, /4474 条规则/);
  assert.match(fields.get("ruleGcsaMeta").textContent, /128 条规则/);
  assert.equal(fields.get("ruleGcsaEnabled").disabled, false);

  // 手动切换网络环境为中国大陆以外。
  regionSelect.value = "non_cn";
  regionSelect.onchange();
  assert.deepEqual(await answer({
    account: "acct-1",
    mode: "auto",
    automaticSupported: true,
    status: "ready",
    regionChoice: "non_cn",
    effectiveRegion: "non_cn",
    communityRules: { enabled: true, count: 22, version: "20261128011702" },
    gcsaRules: { enabled: true, available: true, count: 128, version: "v1-93cffbff" },
  }), { regionChoice: "non_cn" });
  assert.match(fields.get("accelRegionStatus").textContent, /中国大陆以外/);

  // 退出登录后：GCSA 规则开关自动禁用并提示需登录，全局/自动失败关闭提供「切回手动」按钮。
  modes.value = "global";
  modes.onchange();
  await answer({
    account: "",
    mode: "auto",
    automaticSupported: true,
    status: "signed_out",
    failClosed: true,
    offerSwitchToManual: true,
    regionChoice: "cn",
    effectiveRegion: "cn",
    communityRules: { enabled: true, count: 4474, version: "20261128011702" },
    gcsaRules: { enabled: false, available: false, count: 0 },
  });
  assert.equal(fields.get("ruleGcsaEnabled").disabled, true);
  assert.match(fields.get("ruleGcsaMeta").textContent, /需先登录/);
  assert.equal(fields.get("accelSwitchManual").hidden, false);

  fields.get("accelSwitchManual").onclick();
  assert.deepEqual(await answer({
    account: "",
    mode: "manual",
    automaticSupported: true,
    status: "manual",
    failClosed: false,
    offerSwitchToManual: false,
  }), { switchToManual: true });
  assert.equal(modes.value, "manual");
  assert.equal(fields.get("accelSwitchManual").hidden, true);
});

test("DEV/Alpha 渠道开放按分类与本地 .txt 规则导入，Beta/Release 隐藏并禁用", async (t) => {
  const overseasIds = ["VIDEO", "AI", "WEB", "SOCIAL", "NEWS", "DEV", "REFERENCE", "CLOUD"];
  const mainlandIds = ["DOUBAN", "MEITUAN"];
  const ids = [
    "websiteAcceleration",
    "accelMode",
    "accelModeLabel",
    "accelAutoControls",
    "accelRegionLabel",
    "accelRegion",
    "accelRefreshRegion",
    "accelRegionStatus",
    "ruleCommunityTitle",
    "ruleCommunityMeta",
    "ruleCommunityEnabled",
    "ruleCommunityRefresh",
    "ruleCommunityScopeBox",
    "ruleCommunityScopeLabel",
    "ruleCommunityScope",
    "ruleOverseasCategories",
    "ruleMainlandCategories",
    "ruleGcsaTitle",
    "ruleGcsaMeta",
    "ruleGcsaEnabled",
    "ruleGcsaRefresh",
    "ruleCustomCard",
    "ruleCustomTitle",
    "ruleCustomMeta",
    "ruleCustomEnabled",
    "ruleCustomImportText",
    "ruleCustomFile",
    "ruleCustomClear",
    "ruleCustomError",
    "accelState",
    "accelSwitchManual",
    "accelHint",
    ...overseasIds.flatMap((id) => ["catOverseas" + id, "catLabelOverseas" + id]),
    ...mainlandIds.flatMap((id) => ["catMainland" + id, "catLabelMainland" + id]),
  ];
  const fields = new Map(ids.map((id) => [id, { dataset: {}, hidden: false }]));
  for (const selId of ["accelMode", "accelRegion", "ruleCommunityScope"]) {
    const sel = fields.get(selId);
    sel.options = [];
    sel.replaceChildren = (...options) => {
      sel.options = options;
      sel.value = options[0]?.value ?? "";
    };
  }
  globalThis.document = { addEventListener() {}, hidden: false };
  globalThis.Option = class {
    constructor(text, value) {
      Object.assign(this, { text, value, disabled: false });
    }
  };
  const requests = [];
  const root = { querySelector: (selector) => fields.get(selector.slice(1)) };
  const lifecycle = new AbortController();
  const panel = websiteAccelerationPanel(root, lifecycle.signal, (method, input) => {
    assert.equal(method, "websiteAcceleration");
    const { promise, resolve } = Promise.withResolvers();
    requests.push({ input, resolve });
    return promise;
  }, true);
  t.after(() => {
    lifecycle.abort();
    delete globalThis.document;
    delete globalThis.Option;
  });
  const answer = async (data) => {
    const { input, resolve } = requests.shift();
    resolve(data);
    await Promise.resolve();
    return input;
  };

  // 1) Beta 渠道 (devAlphaExtensions: false, globalModeAdmitted: false)：隐藏按分类、全局模式与本地导入卡片。
  panel(true);
  await answer({
    account: "acct-beta",
    mode: "auto",
    automaticSupported: true,
    devAlphaExtensions: false,
    globalModeAdmitted: false,
    status: "ready",
    regionChoice: "cn",
    effectiveRegion: "cn",
    communityRules: { enabled: true, count: 4474, version: "20261128011702" },
    gcsaRules: { enabled: true, available: true, count: 64, version: "v1-93cffbff" },
  });
  assert.deepEqual(fields.get("accelMode").options.map((o) => o.value), ["manual", "auto"]);
  assert.equal(fields.get("ruleCommunityScopeBox").hidden, true);
  assert.equal(fields.get("ruleCustomCard").hidden, true);
  assert.equal(fields.get("ruleOverseasCategories").hidden, true);
  assert.equal(fields.get("ruleMainlandCategories").hidden, true);

  // 2) DEV/Alpha 渠道 (devAlphaExtensions: true, globalModeAdmitted: true)：展示按分类、全局模式与本地导入控件。
  const scopeSelect = fields.get("ruleCommunityScope");
  scopeSelect.value = "categories";
  scopeSelect.onchange();
  assert.deepEqual(await answer({
    account: "acct-dev",
    mode: "auto",
    automaticSupported: true,
    devAlphaExtensions: true,
    globalModeAdmitted: true,
    status: "ready",
    regionChoice: "cn",
    effectiveRegion: "cn",
    communityRules: {
      enabled: true,
      scope: "categories",
      overseasCategories: ["AI", "DEV"],
      mainlandCategories: ["DOUBAN"],
      count: 44,
      version: "20261128011702",
    },
    gcsaRules: { enabled: true, available: true, count: 64, version: "v1-93cffbff" },
    customRules: { available: true, hasSnapshot: false, enabled: false, count: 0, errorCode: "", errorLine: 0 },
  }), { communityScope: "categories" });
  assert.deepEqual(fields.get("accelMode").options.map((o) => o.value), ["manual", "auto", "global"]);
  assert.equal(fields.get("ruleCommunityScopeBox").hidden, false);
  assert.equal(fields.get("ruleOverseasCategories").hidden, false);
  assert.equal(fields.get("ruleMainlandCategories").hidden, true);
  assert.equal(fields.get("catOverseasAI").checked, true);
  assert.equal(fields.get("catOverseasNEWS").checked, false);
  assert.equal(fields.get("ruleCustomCard").hidden, false);
  assert.equal(fields.get("ruleCustomEnabled").disabled, true);
  assert.match(fields.get("ruleCustomMeta").textContent, /仅存本机不上传/);

  // 勾选海外分类 NEWS，以及大陆以外方向下切换大陆分类 MEITUAN。
  fields.get("catOverseasNEWS").checked = true;
  fields.get("catOverseasNEWS").onchange();
  assert.deepEqual(await answer({
    account: "acct-dev",
    mode: "auto",
    automaticSupported: true,
    devAlphaExtensions: true,
    status: "ready",
    regionChoice: "non_cn",
    effectiveRegion: "non_cn",
    communityRules: {
      enabled: true,
      scope: "categories",
      overseasCategories: ["AI", "NEWS", "DEV"],
      mainlandCategories: ["DOUBAN"],
      count: 3,
      version: "20261128011702",
    },
    gcsaRules: { enabled: false, available: true, count: 0 },
    customRules: { available: true, hasSnapshot: false, enabled: false, count: 0 },
  }), { overseasCategories: ["AI", "NEWS", "DEV"] });
  assert.equal(fields.get("ruleOverseasCategories").hidden, true);
  assert.equal(fields.get("ruleMainlandCategories").hidden, false);

  fields.get("catMainlandMEITUAN").checked = true;
  fields.get("catMainlandMEITUAN").onchange();
  assert.deepEqual(await answer({
    account: "acct-dev",
    mode: "auto",
    automaticSupported: true,
    devAlphaExtensions: true,
    status: "ready",
    regionChoice: "non_cn",
    effectiveRegion: "non_cn",
    communityRules: {
      enabled: true,
      scope: "categories",
      overseasCategories: ["AI", "NEWS", "DEV"],
      mainlandCategories: ["DOUBAN", "MEITUAN"],
      count: 22,
    },
    gcsaRules: { enabled: false, available: true, count: 0 },
    customRules: { available: true, hasSnapshot: false, enabled: false, count: 0 },
  }), { mainlandCategories: ["DOUBAN", "MEITUAN"] });

  // 3) 本地 .txt 文件导入：超大文件前端即拦截，整批错误精确显示行号，合法导入与清除闭环。
  const customFile = fields.get("ruleCustomFile");
  customFile.files = [{ name: "huge.txt", size: 300 * 1024, async text() { return ""; } }];
  await customFile.onchange();
  assert.equal(requests.length, 0);
  assert.equal(fields.get("ruleCustomError").hidden, false);
  assert.match(fields.get("ruleCustomError").textContent, /256 KiB/);

  for (const [code, line, pattern] of [
    ["too_many_entries", 2049, /2048/],
    ["duplicate_entry", 4, /第 4 行.*重复/],
    ["empty", 0, /未找到有效规则行/],
    ["invalid_char", 2, /第 2 行.*非法/],
    ["invalid_syntax_or_domain", 3, /第 3 行.*语法或域名/],
  ]) {
    customFile.files = [{ name: "bad.txt", size: 32, async text() { return "bad"; } }];
    const p = customFile.onchange();
    await Promise.resolve();
    await answer({
      account: "acct-dev",
      mode: "auto",
      automaticSupported: true,
      devAlphaExtensions: true,
      status: "ready",
      regionChoice: "cn",
      effectiveRegion: "cn",
      communityRules: { enabled: true, scope: "all", count: 4474 },
      gcsaRules: { enabled: false, available: true, count: 0 },
      customRules: { available: true, hasSnapshot: false, enabled: false, count: 0, errorCode: code, errorLine: line },
    });
    await p;
    assert.equal(fields.get("ruleCustomError").hidden, false);
    assert.match(fields.get("ruleCustomError").textContent, pattern);
  }

  customFile.files = [{
    name: "my-rules.txt",
    size: 48,
    async text() { return "# comment\n+wikipedia.org\n-github.com\n"; },
  }];
  const importPromise = customFile.onchange();
  await Promise.resolve();
  assert.deepEqual(await answer({
    account: "acct-dev",
    mode: "auto",
    automaticSupported: true,
    devAlphaExtensions: true,
    status: "ready",
    regionChoice: "cn",
    effectiveRegion: "cn",
    communityRules: { enabled: true, scope: "all", count: 4474 },
    gcsaRules: { enabled: false, available: true, count: 0 },
    customRules: {
      available: true,
      hasSnapshot: true,
      enabled: true,
      count: 2,
      fileName: "my-rules.txt",
      version: "local-a1b2c3d4",
      updatedAt: "2026-12-08T03:00:00Z",
      errorCode: "",
      errorLine: 0,
    },
  }), {
    importCustomRules: {
      fileName: "my-rules.txt",
      content: "# comment\n+wikipedia.org\n-github.com\n",
    },
  });
  await importPromise;
  assert.equal(fields.get("ruleCustomError").hidden, true);
  assert.equal(fields.get("ruleCustomEnabled").disabled, false);
  assert.equal(fields.get("ruleCustomEnabled").checked, true);
  assert.equal(fields.get("ruleCustomClear").hidden, false);
  assert.match(fields.get("ruleCustomMeta").textContent, /2 条规则 · my-rules\.txt/);

  fields.get("ruleCustomEnabled").checked = false;
  fields.get("ruleCustomEnabled").onchange();
  assert.deepEqual(await answer({
    account: "acct-dev",
    mode: "auto",
    automaticSupported: true,
    devAlphaExtensions: true,
    status: "ready",
    regionChoice: "cn",
    effectiveRegion: "cn",
    communityRules: { enabled: true, scope: "all", count: 4474 },
    gcsaRules: { enabled: false, available: true, count: 0 },
    customRules: { available: true, hasSnapshot: true, enabled: false, count: 2, fileName: "my-rules.txt" },
  }), { customRulesEnabled: false });

  fields.get("ruleCustomClear").onclick();
  assert.deepEqual(await answer({
    account: "acct-dev",
    mode: "auto",
    automaticSupported: true,
    devAlphaExtensions: true,
    status: "ready",
    regionChoice: "cn",
    effectiveRegion: "cn",
    communityRules: { enabled: true, scope: "all", count: 4474 },
    gcsaRules: { enabled: false, available: true, count: 0 },
    customRules: { available: true, hasSnapshot: false, enabled: false, count: 0 },
  }), { clearCustomRules: true });
  assert.equal(fields.get("ruleCustomClear").hidden, true);
});

test("Android A-1 账号与额度卡片：常驻 128-bit 已用/剩余流量（缺失回退 —）、原生登录与退出、零节点暴露", async (t) => {
  const ids = [
    "signedOut",
    "directTitle",
    "directHint",
    "login",
    "summary",
    "identity",
    "planStatus",
    "plan",
    "quotaRows",
    "usedLabel",
    "usedValue",
    "remainingLabel",
    "remainingValue",
    "accountActions",
    "signOut",
  ];
  const fields = new Map(
    ids.map((id) => [
      id,
      {
        dataset: {},
        hidden: id === "signedOut" || id === "quotaRows" || id === "accountActions",
        disabled: false,
        tagName: id === "login" || id === "signOut" ? "BUTTON" : "DIV",
        textContent: id === "usedValue" || id === "remainingValue" ? "—" : "",
      },
    ]),
  );
  globalThis.document = { addEventListener() {}, hidden: false };
  const requests = [];
  const root = { querySelector: (selector) => fields.get(selector.slice(1)) ?? null };
  const lifecycle = new AbortController();
  t.after(() => {
    lifecycle.abort();
    delete globalThis.document;
  });

  initializeAccountQuotaCard(root, lifecycle.signal, (action, input = {}) => {
    const { promise, resolve, reject } = Promise.withResolvers();
    requests.push({ action, input, resolve, reject });
    return promise;
  }, "zh-CN");

  // 初始无节点控件：文案绝不提及“订阅节点”。
  assert.equal(fields.get("directTitle").textContent, "尚未登录 Aegis Link");
  assert.doesNotMatch(fields.get("directHint").textContent, /节点/);
  assert.equal(fields.get("usedLabel").textContent, "已用流量");
  assert.equal(fields.get("remainingLabel").textContent, "剩余流量");
  assert.equal(fields.get("signOut").textContent, "退出登录");

  // 1) 未登录（401 -> signin）：展示登录入口，点击按钮发起原生 login。
  assert.equal(requests[0].action, "session");
  requests.shift().reject("signin");
  await Promise.resolve();
  assert.equal(fields.get("signedOut").hidden, false);
  assert.equal(fields.get("summary").hidden, true);
  assert.equal(fields.get("quotaRows").hidden, true);

  fields.get("login").onclick();
  assert.equal(requests[0].action, "login");
  requests.shift().resolve(true);
  await Promise.resolve();

  // 2) 重新核验登录成功：套餐返回前流量两行即常驻显示「—」，返回有效 128-bit 计数后精确格式化。
  globalThis.document.hidden = false;
  // 模拟页面重新可见触发重验：改用新实例直接覆盖已登录与缺字段回退。
  const signedInLifecycle = new AbortController();
  t.after(() => signedInLifecycle.abort());
  initializeAccountQuotaCard(root, signedInLifecycle.signal, (action, input = {}) => {
    const { promise, resolve, reject } = Promise.withResolvers();
    requests.push({ action, input, resolve, reject });
    return promise;
  }, "zh-CN");

  assert.equal(requests[0].action, "session");
  requests.shift().resolve({
    id: "user-android-1",
    email: "user@example.com",
    origin: "https://link.gcsa.com",
    proxyControls: false,
  });
  await Promise.resolve();
  assert.equal(fields.get("identity").textContent, "user@example.com");
  assert.equal(fields.get("quotaRows").hidden, false);
  assert.equal(fields.get("usedValue").textContent, "—");
  assert.equal(fields.get("remainingValue").textContent, "—");
  assert.equal(fields.get("accountActions").hidden, false);

  assert.equal(requests[0].action, "subscription");
  assert.deepEqual(requests[0].input, { account: "user-android-1" });
  requests.shift().resolve({
    state: "active",
    plan: "Aegis Pro",
    end: "2026-12-31T00:00:00Z",
    quotaBytes: "340282366920938463463374607431768211455",
    usedBytes: "1073741824",
    remainingBytes: "340282366920938463463374607430694469631",
  });
  await Promise.resolve();
  assert.equal(fields.get("planStatus").textContent, "订阅有效");
  assert.equal(fields.get("planStatus").dataset.active, "true");
  assert.equal(fields.get("usedValue").textContent, "1.00 GiB");
  assert.notEqual(fields.get("remainingValue").textContent, "—");

  // 3) 退出登录暂时断网时保留已核验状态并提示重试；随后退出成功立即撤销展示并切回未登录。
  const firstSignOut = fields.get("signOut").onclick();
  assert.equal(fields.get("signOut").disabled, true);
  assert.equal(requests[0].action, "logout");
  assert.deepEqual(requests[0].input, { account: "user-android-1" });
  requests.shift().reject("network");
  await firstSignOut;
  assert.equal(fields.get("signOut").disabled, false);
  assert.equal(fields.get("signedOut").hidden, true);
  assert.match(fields.get("plan").textContent, /退出登录失败/);

  const secondSignOut = fields.get("signOut").onclick();
  assert.equal(requests[0].action, "logout");
  requests.shift().resolve(true);
  await secondSignOut;
  assert.equal(fields.get("signedOut").hidden, false);
  assert.equal(fields.get("summary").hidden, true);
  assert.equal(fields.get("quotaRows").hidden, true);
  assert.equal(fields.get("identity").textContent, "");
});

test("native proxy settings use the shell's sign-in action and recheck a stale quota response", async (t) => {
  const fields = new Map(["summary", "identity", "planStatus", "plan", "quotaRows",
    "usedValue", "remainingValue"].map(id => [id, {dataset: {}, textContent: ""}]));
  const root = {
    hidden: false,
    querySelector: selector => selector === "#summary" ? null : fields.get(selector.slice(1)) ?? null,
  };
  globalThis.document = {addEventListener() {}, hidden: false};
  const lifecycle = new AbortController();
  t.after(() => {
    lifecycle.abort();
    delete globalThis.document;
  });
  const signIn = [];
  const init = call => initializeAccountQuotaCard(root, lifecycle.signal, call, "en",
    required => signIn.push(required));

  await init(async () => { throw "signin"; });
  assert.deepEqual(signIn, [true]);
  assert.equal(root.hidden, true);

  await init(async action => {
    if (action === "session") return {id: "account", email: "fixture@example.test", proxyControls: false};
    assert.equal(action, "subscription");
    throw "signin";
  });
  assert.deepEqual(signIn, [true, false]);
  assert.equal(root.hidden, false);
  assert.equal(fields.get("plan").textContent, "Checking sign-in status…");
});

test("Android 设置账号卡片：无 proxyNodes 且会话未返回时立即展示网站加速并在 Beta 隐藏全局模式", async (t) => {
  const fields = new Map([
    "signedOut", "directTitle", "directHint", "summary", "identity",
    "planStatus", "plan", "quotaRows", "usedLabel", "usedValue",
    "remainingLabel", "remainingValue", "accountActions", "signOut", "login",
    "websiteAcceleration", "accelMode", "accelModeLabel", "accelState",
    "accelSwitchManual", "accelHint",
  ].map((id) => [id, { dataset: {}, textContent: "", hidden: id === "websiteAcceleration" }]));
  const modes = fields.get("accelMode");
  modes.options = [];
  modes.replaceChildren = (...options) => {
    modes.options = options;
    modes.value = options[0]?.value ?? "";
  };
  const requests = [];
  const root = {
    hidden: false,
    querySelector: (selector) => fields.get(selector.slice(1)) ?? null,
  };
  globalThis.document = { addEventListener() {}, hidden: false };
  const originalNavigator = Object.getOwnPropertyDescriptor(globalThis, "navigator");
  Object.defineProperty(globalThis, "navigator", {
    configurable: true,
    value: { platform: "Linux armv8l" },
  });
  globalThis.Option = class {
    constructor(text, value) {
      Object.assign(this, { text, value, disabled: false });
    }
  };
  const lifecycle = new AbortController();
  t.after(() => {
    lifecycle.abort();
    delete globalThis.document;
    delete globalThis.Option;
    if (originalNavigator) {
      Object.defineProperty(globalThis, "navigator", originalNavigator);
    } else {
      delete globalThis.navigator;
    }
  });

  initializeAccountQuotaCard(root, lifecycle.signal, (action, input = {}) => {
    const { promise, resolve, reject } = Promise.withResolvers();
    requests.push({ action, input, resolve, reject });
    return promise;
  }, "zh-CN");

  // 初始化阶段（无 proxyNodes）即刻展示 websiteAcceleration 面板。
  assert.equal(fields.get("websiteAcceleration").hidden, false);
  const initialAccel = requests.find((r) => r.action === "websiteAcceleration");
  assert.ok(initialAccel);
  requests.splice(requests.indexOf(initialAccel), 1);
  initialAccel.resolve({
    account: "",
    mode: "global",
    automaticSupported: false,
    globalModeAdmitted: true,
    devAlphaExtensions: true,
    status: "signed_out",
    failClosed: true,
    offerSwitchToManual: true,
    skippedUnsafeReload: false,
  });
  await Promise.resolve();
  assert.deepEqual(modes.options.map((o) => o.value), ["manual", "auto", "global"]);
  assert.equal(modes.options[1].disabled, true);
  assert.equal(fields.get("accelSwitchManual").hidden, false);

  // Beta 渠道 globalModeAdmitted=false：隐藏全局选项，保留手动，并禁用未开放的自动选项。
  const sessionReq = requests.find((r) => r.action === "session");
  assert.ok(sessionReq);
  requests.splice(requests.indexOf(sessionReq), 1);
  sessionReq.reject("network");
  await Promise.resolve();
  assert.equal(fields.get("websiteAcceleration").hidden, false);

  // session 失败后 showWebsiteAccel(true) 触发的轮询回包先放行，面板保持可见。
  const recoveryPoll = requests.find((r) => r.action === "websiteAcceleration");
  assert.ok(recoveryPoll);
  requests.splice(requests.indexOf(recoveryPoll), 1);
  recoveryPoll.resolve({
    account: "",
    mode: "global",
    automaticSupported: false,
    globalModeAdmitted: true,
    devAlphaExtensions: true,
    status: "signed_out",
    failClosed: true,
    offerSwitchToManual: true,
    skippedUnsafeReload: false,
  });
  await Promise.resolve();
  assert.equal(fields.get("accelSwitchManual").hidden, false);

  // 切回 Beta 状态刷新验证隐藏 global。
  fields.get("accelSwitchManual").onclick();
  const betaAccel = requests.find((r) => r.action === "websiteAcceleration");
  assert.ok(betaAccel);
  assert.deepEqual(betaAccel.input, { switchToManual: true });
  requests.splice(requests.indexOf(betaAccel), 1);
  betaAccel.resolve({
    account: "",
    mode: "manual",
    automaticSupported: false,
    globalModeAdmitted: false,
    devAlphaExtensions: false,
    status: "manual",
    failClosed: false,
    offerSwitchToManual: false,
    skippedUnsafeReload: false,
  });
  await Promise.resolve();
  assert.deepEqual(modes.options.map((o) => o.value), ["manual", "auto"]);
  assert.equal(modes.options[1].disabled, true);
  assert.equal(fields.get("accelSwitchManual").hidden, true);
});

test("Windows proxy settings DOM with proxyNodes initializes signed-out copy without ReferenceError", async (t) => {
  const makeSelect = () => ({
    options: [],
    replaceChildren(...items) {
      this.options = items;
      this.value = items[0]?.value ?? "";
    },
    add(opt) {
      this.options.push(opt);
    },
    onchange: null,
    value: "",
  });
  const fields = new Map([
    ["proxyMode", makeSelect()],
    ["proxyNodes", makeSelect()],
    ...["proxies", "proxyState", "proxyHint", "proxyModeLabel", "proxyNodeLabel",
      "signedOut", "directTitle", "directHint", "summary", "identity",
      "planStatus", "plan", "quotaRows", "usedLabel", "usedValue",
      "remainingLabel", "remainingValue", "accountActions", "signOut", "login"]
      .map((id) => [id, { dataset: {}, textContent: "", hidden: false }]),
  ]);
  const root = {
    hidden: false,
    querySelector: (selector) => fields.get(selector.slice(1)) ?? null,
  };
  globalThis.document = { addEventListener() {}, hidden: false };
  const originalNavigator = Object.getOwnPropertyDescriptor(globalThis, "navigator");
  Object.defineProperty(globalThis, "navigator", {
    configurable: true,
    value: { platform: "Win32" },
  });
  globalThis.Option = class {
    constructor(text, value) {
      Object.assign(this, { text, value, disabled: false });
    }
  };
  const lifecycle = new AbortController();
  t.after(() => {
    lifecycle.abort();
    delete globalThis.document;
    delete globalThis.Option;
    if (originalNavigator) {
      Object.defineProperty(globalThis, "navigator", originalNavigator);
    } else {
      delete globalThis.navigator;
    }
  });

  const requests = [];
  initializeAccountQuotaCard(root, lifecycle.signal, (action, input = {}) => {
    const { promise, resolve, reject } = Promise.withResolvers();
    requests.push({ action, input, resolve, reject });
    return promise;
  }, "en");

  assert.equal(fields.get("directTitle").textContent, "Connected directly");
  assert.ok(requests.some((r) => r.action === "session"));
});
