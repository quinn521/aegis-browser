// 代理页只选择普通资料的模式，不能创建网站规则或把旧会话结果带给新用户。
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdtempSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import { stripTypeScriptTypes } from "node:module";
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

  // 连接就绪也必须匹配当前节点，不能把其他节点当作已连接。
  modes.onchange();
  await answer({...switched, node: '@node:stale'});
  assert.match(fields.get('proxyState').textContent, /尚未确认/);
  assert.equal(fields.get('proxyState').dataset.state, 'unknown');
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

test("代理套餐状态按界面语言显示，用户的套餐名不翻译", () => {
  for (const [zh, traditional, title, expired] of [
    [true, true, "訂閱有效", "訂閱已到期"],
    [true, false, "订阅有效", "订阅已到期"],
    [false, false, "Active", "Subscription expired"],
  ]) {
    const result = planDetails({ plan: "开发套餐", end: "2026-12-15T05:54:31Z" }, zh, traditional);
    assert.equal(result.status, title);
    assert.ok(result.details.startsWith("开发套餐 · "));
    assert.equal(planDetails({state: "expired"}, zh, traditional).status, expired);
  }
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
  await answer({ mode: "manual", devAlphaExtensions: true });
  assert.deepEqual(modes.options.map(o => o.value), ["manual", "auto"]);

  panel(true);
  assert.deepEqual(await answer({
    account: "acct-1",
    mode: "manual",
    automaticSupported: true,
    globalModeAdmitted: true,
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
    globalModeAdmitted: true,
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
    globalModeAdmitted: true,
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
    globalModeAdmitted: true,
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
    globalModeAdmitted: true,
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
    const { promise, resolve, reject } = Promise.withResolvers();
    requests.push({ input, resolve, reject });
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
  const modes = fields.get("accelMode");
  const initialRead = panel(true);
  assert.equal(modes.disabled, true);
  assert.deepEqual(modes.options.map(o => o.value), ["manual", "auto"]);
  requests.shift().reject(new Error("Local state unavailable"));
  await initialRead;
  assert.equal(fields.get("accelState").dataset.state, "error");
  assert.equal(modes.disabled, true);
  assert.deepEqual(modes.options.map(o => o.value), ["manual", "auto"]);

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
  assert.equal(modes.disabled, false);
  assert.equal(modes.value, "auto");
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
    globalModeAdmitted: true,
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
    globalModeAdmitted: true,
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
      globalModeAdmitted: true,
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
    globalModeAdmitted: true,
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
    globalModeAdmitted: true,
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
    globalModeAdmitted: true,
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
  const { initialize, html } = await androidResources();
  const { fields, root, lifecycle } = accountFixture(t, html, "Linux armv8l");
  const tick = () => new Promise(resolve => setImmediate(resolve));
  const timers = new Map();
  let nextTimerId = 0;
  const origSetTimeout = globalThis.setTimeout;
  const origClearTimeout = globalThis.clearTimeout;
  globalThis.setTimeout = (callback, delay) => {
    const id = ++nextTimerId;
    timers.set(id, { callback, delay });
    return id;
  };
  globalThis.clearTimeout = (id) => { timers.delete(id); };
  t.after(() => {
    globalThis.setTimeout = origSetTimeout;
    globalThis.clearTimeout = origClearTimeout;
  });
  const requests = [];
  const call = (action, input = {}) => {
    if (action === "websiteAcceleration") {
      return Promise.resolve({ mode: "manual", globalSupported: false });
    }
    const { promise, resolve, reject } = Promise.withResolvers();
    requests.push({ action, input, resolve, reject });
    return promise;
  };
  initialize(root, lifecycle.signal, call, "zh-CN");

  // 初始无节点控件：文案绝不提及“订阅节点”。
  assert.equal(fields.get("directTitle").textContent, "尚未登录 Aegis Link");
  assert.doesNotMatch(fields.get("directHint").textContent, /节点/);
  assert.equal(fields.get("usedLabel").textContent, "已用流量");
  assert.equal(fields.get("remainingLabel").textContent, "剩余流量");
  assert.equal(fields.get("signOut").textContent, "退出登录");

  // 1) 未登录（401 -> signin）：展示登录入口，点击按钮发起原生 login。
  await tick();
  assert.equal(requests[0].action, "session");
  requests.shift().reject("signin");
  await tick();
  assert.equal(fields.get("signedOut").hidden, false);
  assert.equal(fields.get("summary").hidden, true);
  assert.equal(fields.get("quotaRows").hidden, true);

  fields.get("login").onclick();
  assert.equal(requests[0].action, "login");
  requests.shift().resolve(true);
  await tick();

  // 2) 重新核验登录成功：套餐返回前流量两行即常驻显示「—」，返回有效 128-bit 计数后精确格式化。
  const user = {
    id: "user-android-1",
    email: "user@example.com",
    origin: "https://link.gcsa.com",
    proxyControls: false,
  };
  const subscription = {
    state: "active",
    plan: "Aegis Pro",
    end: "2026-12-31T00:00:00Z",
    quotaBytes: "340282366920938463463374607431768211455",
    usedBytes: "1073741824",
    remainingBytes: "340282366920938463463374607430694469631",
  };
  lifecycle.abort();
  const signedInLifecycle = new AbortController();
  t.after(() => signedInLifecycle.abort());
  initialize(root, signedInLifecycle.signal, call, "zh-CN");

  await tick();
  assert.equal(requests[0].action, "session");
  requests.shift().resolve(user);
  await tick();
  assert.equal(fields.get("identity").textContent, "user@example.com");
  assert.equal(fields.get("quotaRows").hidden, false);
  assert.equal(fields.get("usedValue").textContent, "—");
  assert.equal(fields.get("remainingValue").textContent, "—");
  assert.equal(fields.get("accountActions").hidden, false);

  assert.equal(requests[0].action, "subscription");
  assert.deepEqual(requests[0].input, { account: "user-android-1" });
  requests.shift().resolve(subscription);
  await tick();
  assert.equal(fields.get("planStatus").textContent, "订阅有效");
  assert.equal(fields.get("planStatus").dataset.active, "true");
  assert.equal(fields.get("usedValue").textContent, "1.00 GiB");
  assert.notEqual(fields.get("remainingValue").textContent, "—");

  // 3) 退出登录暂时断网时先撤销旧预览并提示重试（不误切未登录），待定时复核恢复会话后再次退出立即撤销展示并切回未登录。
  const firstSignOut = fields.get("signOut").onclick();
  assert.equal(fields.get("signOut").disabled, true);
  await tick();
  assert.equal(requests[0].action, "logout");
  assert.deepEqual(requests[0].input, { account: "user-android-1" });
  requests.shift().reject("network");
  await firstSignOut;
  assert.equal(fields.get("signOut").disabled, false);
  assert.equal(fields.get("signedOut").hidden, true);
  assert.match(fields.get("plan").textContent, /退出登录失败/);

  const recheck = [...timers.entries()].find(([, entry]) => entry.delay === 10000);
  assert.ok(recheck, "退出失败后应安排 10 秒会话复核");
  timers.delete(recheck[0]);
  recheck[1].callback();
  await tick();
  assert.equal(requests[0].action, "session");
  requests.shift().resolve(user);
  await tick();
  assert.equal(requests[0].action, "subscription");
  requests.shift().resolve(subscription);
  await tick();

  const secondSignOut = fields.get("signOut").onclick();
  await tick();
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

let androidSnapshot;
function androidResources() {
  return androidSnapshot ??= replayAndroidResources();
}

async function replayAndroidResources() {
  const patches = fileURLToPath(new URL("../patches-android/", import.meta.url));
  const series = readFileSync(join(patches, "series"), "utf8").split(/\r?\n/)
    .map(line => line.trim()).filter(line => line && !line.startsWith("#"));
  const files = series.map(name => {
    assert.match(name, /^[\w-][\w.-]*\.patch$/);
    return join(patches, name);
  });
  const cwd = mkdtempSync(join(tmpdir(), "aegis-webui-"));
  try {
    const env = Object.fromEntries(Object.entries(process.env)
      .filter(([key]) => !/^GIT_/i.test(key)));
    execFileSync("git", ["init", "-q"], { cwd, env });
    const dir = "chrome/browser/resources/aegis";
    // 分批传入，避免在 Windows 上超过进程命令行长度限制。
    for (let i = 0; i < files.length; i += 32) {
      execFileSync("git", ["apply", "--whitespace=nowarn",
        "--include=" + dir + "/aegis.html", "--include=" + dir + "/account_proxy.js",
        "--", ...files.slice(i, i + 32)], { cwd, env });
    }
    const module = await import(pathToFileURL(join(cwd, dir, "account_proxy.js")));
    return {
      initialize: module.initializeAccountQuotaCard,
      html: readFileSync(join(cwd, dir, "aegis.html"), "utf8"),
    };
  } catch (error) {
    throw new Error("Failed to replay Android WebUI resources for the account quota card", { cause: error });
  } finally {
    rmSync(cwd, { recursive: true, force: true });
  }
}

function accountFixture(t, html, platform) {
  const fields = new Map();
  for (const [tag, name, id] of html.matchAll(/<([\w-]+)\b[^>]*?\sid="([^"]+)"[^>]*>/g)) {
    fields.set(id, {
      tagName: name.toUpperCase(), dataset: {}, textContent: "", value: "",
      hidden: /\shidden(?:\s|>)/.test(tag),
      replaceChildren(...items) {
        // HTMLOptionsCollection 是类数组，没有 Array.prototype.some。
        this.options = { ...items, length: items.length };
        this.value = items[0]?.value ?? "";
      },
    });
  }
  const summary = html.includes('class="summary"') ? {} : null;
  const root = { querySelector: selector =>
    selector === ".summary" ? summary : fields.get(selector.slice(1)) ?? null };
  const lifecycle = new AbortController();
  for (const [key, value] of Object.entries({
    navigator: { platform },
    document: { hidden: false, documentElement: { lang: "zh-CN" }, addEventListener() {} },
    Option: class { constructor(text, value) { Object.assign(this, { text, value }); } },
  })) {
    const previous = Object.getOwnPropertyDescriptor(globalThis, key);
    Object.defineProperty(globalThis, key, { configurable: true, writable: true, value });
    t.after(() => {
      if (previous) Object.defineProperty(globalThis, key, previous);
      else delete globalThis[key];
    });
  }
  t.after(() => lifecycle.abort());
  return { fields, root, lifecycle };
}

// Load the actual settings lifecycle and desktop bridge with WebUI dependencies injected.
function desktopSettings() {
  const read = path => readFileSync(new URL(
    "../overlay/chrome/browser/resources/" + path, import.meta.url), "utf8");
  const page = "settings/aegis_page/aegis_page";
  const html = read(page + ".html");
  assert.match(html, /<div id="feature-content" inert>[\s\S]*id="proxy-root"/);
  assert.match(html, /#feature-content\[inert\][^{]*\{\s*visibility: hidden/);
  const source = read(page + ".ts");
  const methods = source.slice(source.indexOf("private async prepareContent_"),
    source.indexOf("private status_(")).replaceAll("await import(", "await load(");
  const bridge = read("aegis/proxy.js").split("if (location.origin")[0]
    .replace(/^import .*$/gm, "").replace("export function", "function");
  const createProxy = new Function("sendWithPromise", "initializeAccountQuotaCard",
    bridge + "return {initializeProxy};");
  const Page = new Function("load", "loadTimeData", "globalThis", "window",
    "return " + stripTypeScriptTypes("class Page { " + methods + " }"));
  return {
    html: html.split('id="proxy-root"')[1].split("</template>")[0]
      .replace(/<if expr="is_win">[\s\S]*?<\/if>/g, ""),
    initialize(root, signal, call, lang, signin) {
      const proxy = createProxy((message, action, input) => {
        assert.equal(message, "aegisLinkAccount");
        return call(action, input);
      }, initializeAccountQuotaCard);
      const fakeWindow = {
        setTimeout: (...args) => globalThis.setTimeout(...args),
        clearTimeout: id => globalThis.clearTimeout(id),
        requestAnimationFrame: fn => globalThis.setTimeout(fn, 0),
        cancelAnimationFrame: id => globalThis.clearTimeout(id),
      };
      const Settings = Page(async path => path === "/aegis/proxy.js" ? proxy : {},
        { getString: () => lang },
        { AegisI18n: { setLocale() {}, translate() {}, t: x => x } },
        fakeWindow);
      const elements = { "proxy-root": root, "feature-content": root.parentElement,
        "load-retry": {}, "load-message": {} };
      const settings = new Settings();
      settings.mode = "proxy";
      settings.element_ = id => elements[id];
      settings.checkedRoot_ = () => ({ querySelectorAll: () => [] });
      settings.translate_ = x => x;
      Object.defineProperty(settings, "needsSignin_", { set: signin });
      return settings.prepareContent_(signal);
    },
  };
}

test("Android 与 macOS 在门户响应前和失败后均可恢复本地模式", async t => {
  const android = await androidResources();
  const desktop = desktopSettings();
  for (const mac of [false, true]) {
    for (const error of ["signin", "network"]) {
      await t.test((mac ? "macOS " : "Android ") + error, async t => {
        const { fields, root, lifecycle } = accountFixture(t,
          mac ? desktop.html : android.html, mac ? "MacIntel" : "Linux armv8l");
        assert.equal(fields.has("proxyNodes"), false);
        const session = Promise.withResolvers();
        const changes = [];
        const state = {
          mode: mac ? "global" : "auto", globalSupported: mac,
          globalModeAdmitted: true, automaticSupported: true,
          status: "unavailable", failClosed: true, offerSwitchToManual: true,
        };
        const initialize = mac ? desktop.initialize : android.initialize;
        const local = Promise.withResolvers();
        root.parentElement = { inert: true };
        if (mac) fields.get("identity").textContent = "stale";
        const signin = [];
        const ready = initialize(root, lifecycle.signal, async (action, input) => {
          if (action === "session") return session.promise;
          changes.push({ action, input });
          if (mac && changes.length === 1) return local.promise;
          if (input.switchToManual) return { ...state, mode: "manual",
            status: "manual", failClosed: false, offerSwitchToManual: false };
          return { ...state, mode: input.mode ?? state.mode };
        }, "zh-CN", mac ? required => signin.push(required) : undefined);
        const modes = fields.get("accelMode");
        const button = fields.get("accelSwitchManual");
        const options = () => Array.from(modes.options, option => option.value);
        const expected = mac ? ["manual", "auto", "global"] : ["manual", "auto"];
        function checkRecovery() {
          assert.equal(fields.get("websiteAcceleration").hidden, false);
          assert.deepEqual(options(), expected);
          assert.equal(modes.value, state.mode);
          assert.equal(fields.get("accelAutoControls").hidden, mac);
          assert.equal(button.hidden, false);
        }
        const tick = () => new Promise(resolve => setImmediate(resolve));
        await tick();
        if (mac) {
          assert.equal(root.parentElement.inert, true);
          assert.equal(changes.length, 1);
          local.resolve(state);
          await tick();
          assert.equal(root.parentElement.inert, false);
          assert.equal(fields.get("identity").textContent, "");
          assert.equal(fields.get("quotaRows").hidden, true);
          assert.deepEqual(signin, []);
          checkRecovery();
          await button.onclick();
          assert.deepEqual(changes.at(-1), {
            action: "websiteAcceleration", input: { switchToManual: true },
          });
          assert.equal(modes.value, "manual");
          assert.equal(button.hidden, true);
          modes.value = state.mode;
          await modes.onchange();
        }
        checkRecovery();
        session.reject(error);
        await tick();
        await ready;
        assert.equal(root.hidden, false);
        assert.equal(fields.get("quotaRows").hidden, true);
        if (mac) assert.deepEqual(signin, [error === "signin"]);
        else assert.equal(fields.get("signedOut").hidden, error !== "signin");
        checkRecovery();

        await button.onclick();
        assert.deepEqual(changes.at(-1), {
          action: "websiteAcceleration", input: { switchToManual: true },
        });
        assert.equal(modes.value, "manual");
        assert.equal(button.hidden, true);
        assert.equal(fields.get("accelAutoControls").hidden, true);
        modes.value = "auto";
        await modes.onchange();
        assert.deepEqual(changes.at(-1), { action: "websiteAcceleration", input: { mode: "auto" } });
        assert.equal(fields.get("accelAutoControls").hidden, false);
        assert.deepEqual(options(), expected);
      });
    }
  }
});

test("macOS 会话过期后立即重读本地状态，撤销 Ready 和 GCSA 并显示恢复入口", async t => {
  const desktop = desktopSettings();
  const { root, fields, lifecycle } = accountFixture(t, desktop.html, "MacIntel");
  root.parentElement = { inert: true };
  const session = Promise.withResolvers();
  const calls = [];
  await desktop.initialize(root, lifecycle.signal, async action => {
    if (action === "session") return session.promise;
    calls.push(action);
    return calls.length === 1
      ? { mode: "auto", status: "ready", gcsaRules: { available: true, enabled: true } }
      : { mode: "auto", status: "signed_out", offerSwitchToManual: true };
  }, "zh-CN", () => {});
  const status = fields.get("accelState");
  const gcsa = fields.get("ruleGcsaEnabled");
  const manual = fields.get("accelSwitchManual");
  assert.equal(status.dataset.state, "ready");
  assert.equal(gcsa.disabled, false);
  assert.equal(manual.hidden, true);
  session.reject("signin");
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(calls, ["websiteAcceleration", "websiteAcceleration"]);
  assert.equal(status.dataset.state, "error");
  assert.match(status.textContent, /请登录/);
  assert.equal(gcsa.disabled, true);
  assert.equal(gcsa.checked, false);
  assert.equal(manual.hidden, false);
  assert.equal(root.hidden, false);
});

test("macOS 会话核验成功后订阅被拒，立即重读本地状态并等待会话复核再提示登录", async t => {
  const desktop = desktopSettings();
  const { root, fields, lifecycle } = accountFixture(t, desktop.html, "MacIntel");
  root.parentElement = { inert: true };
  const subscription = Promise.withResolvers();
  const signin = [];
  const calls = [];
  let cleared = false;
  await desktop.initialize(root, lifecycle.signal, async action => {
    calls.push(action);
    if (action === "session") return { id: "a", email: "a@example.test",
      websiteAcceleration: true, proxyControls: false };
    if (action === "subscription") return subscription.promise;
    return cleared
      ? { mode: "auto", status: "signed_out", offerSwitchToManual: true }
      : { mode: "auto", status: "ready", gcsaRules: { available: true, enabled: true } };
  }, "zh-CN", required => signin.push(required));
  await new Promise(resolve => setImmediate(resolve));
  assert.ok(calls.includes("subscription"));
  assert.equal(fields.get("accelState").dataset.state, "ready");
  assert.equal(fields.get("ruleGcsaEnabled").checked, true);
  assert.equal(fields.get("accelSwitchManual").hidden, true);

  // 原生层在订阅返回 401/403 时先清除会话，再通知 WebUI。
  calls.length = 0;
  cleared = true;
  subscription.reject("signin");
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(calls, ["websiteAcceleration"]);
  assert.equal(fields.get("accelState").dataset.state, "error");
  assert.equal(fields.get("ruleGcsaEnabled").checked, false);
  assert.equal(fields.get("ruleGcsaEnabled").disabled, true);
  assert.equal(fields.get("accelSwitchManual").hidden, false);
  assert.deepEqual(signin, [false]);
});

test("macOS 切换模式期间确认退出，写入结束后才读取退出状态", async t => {
  const desktop = desktopSettings();
  const { root, fields, lifecycle } = accountFixture(t, desktop.html, "MacIntel");
  root.parentElement = { inert: true };
  const session = Promise.withResolvers();
  const mutation = Promise.withResolvers();
  const inputs = [];
  const signin = [];
  await desktop.initialize(root, lifecycle.signal, async (action, input) => {
    if (action === "session") return session.promise;
    inputs.push(input);
    if (input.mode) return mutation.promise;
    return inputs.length === 1 ? { mode: "manual" } :
      { mode: "auto", status: "signed_out", offerSwitchToManual: true };
  }, "zh-CN", required => signin.push(required));
  const modes = fields.get("accelMode");
  modes.value = "auto";
  const write = modes.onchange();
  session.reject("signin");
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(signin, [true]);
  assert.deepEqual(inputs, [{}, { mode: "auto" }]);
  mutation.resolve({ mode: "auto", status: "ready" });
  await write;
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(inputs, [{}, { mode: "auto" }, {}]);
  assert.equal(modes.value, "auto");
  assert.match(fields.get("accelState").textContent, /请登录/);
  assert.equal(fields.get("accelSwitchManual").hidden, false);
});

test("账号卡片主动退出等待本地写入后重读，忽略旧套餐回包", async t => {
  // 原生设置由外壳处理退出，单独覆盖共享卡片的可选退出按钮。
  const { root, fields, lifecycle } = accountFixture(t,
    desktopSettings().html + '<button id="signOut"></button>', "MacIntel");
  const local = Promise.withResolvers();
  const subscription = Promise.withResolvers();
  const mutation = Promise.withResolvers();
  const calls = [];
  const ready = initializeAccountQuotaCard(root, lifecycle.signal, async (action, input) => {
    calls.push(action);
    if (action === "session") return { id: "a", email: "a@example.test",
      websiteAcceleration: true, proxyControls: false };
    if (action === "subscription") return subscription.promise;
    if (action === "logout") return true;
    if (input.switchToManual) return mutation.promise;
    if (calls.length === 1) return local.promise;
    return calls.includes("logout") ? { mode: "manual" } :
      { mode: "auto", status: "unavailable", offerSwitchToManual: true };
  });
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(calls, ["websiteAcceleration", "session", "subscription"]);
  local.resolve({ mode: "auto", status: "signed_out", offerSwitchToManual: true });
  await ready;
  assert.equal(calls.at(-1), "websiteAcceleration");
  assert.equal(fields.get("accelSwitchManual").hidden, false);
  const write = fields.get("accelSwitchManual").onclick();
  await fields.get("signOut").onclick();
  assert.equal(calls.at(-1), "logout");
  mutation.resolve({ mode: "manual" });
  await write;
  subscription.resolve({ plan: "stale" });
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(calls.slice(3), ["websiteAcceleration", "websiteAcceleration",
    "logout", "websiteAcceleration"]);
  assert.equal(fields.get("identity").textContent, "");
  assert.equal(fields.get("plan").textContent, "");
  assert.equal(fields.get("accelMode").value, "manual");
});

test("macOS 离开设置页后本地和门户回包均不能重新显示内容", async t => {
  const desktop = desktopSettings();
  const { root, fields, lifecycle } = accountFixture(t, desktop.html, "MacIntel");
  root.parentElement = { inert: true };
  const local = Promise.withResolvers();
  const session = Promise.withResolvers();
  const calls = [];
  const signin = [];
  const ready = desktop.initialize(root, lifecycle.signal, action => {
    calls.push(action);
    return action === "session" ? session.promise : local.promise;
  }, "zh-CN", required => signin.push(required));
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(calls.sort(), ["session", "websiteAcceleration"]);
  lifecycle.abort();
  local.resolve({ mode: "global", globalModeAdmitted: true, offerSwitchToManual: true });
  session.resolve({ id: "old", email: "old@example.test", websiteAcceleration: true });
  await ready;
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(root.parentElement.inert, true);
  assert.equal(fields.get("identity").textContent, "");
  assert.equal(fields.get("accelMode").value, "manual");
  assert.deepEqual(signin, []);
  assert.equal(calls.length, 2);
});
