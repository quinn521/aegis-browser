// 代理页只选择普通资料的模式，不能创建网站规则或把旧会话结果带给新用户。
import assert from "node:assert/strict";
import { test } from "node:test";
import {
  formatQuotaBytes,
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
