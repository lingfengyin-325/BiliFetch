// service worker：保证 offscreen 存活、转发指令、落地状态
let creating = null;
async function ensureOffscreen() {
  try {
    if (chrome.runtime.getContexts) {
      const list = await chrome.runtime.getContexts({ contextTypes: ["OFFSCREEN_DOCUMENT"] });
      if (list && list.length) return;
    }
  } catch (e) { /* 旧版本无此 API */ }
  if (creating) return creating;
  creating = chrome.offscreen.createDocument({
    url: "offscreen.html",
    reasons: ["BLOBS"],
    justification: "在浏览器内下载分片、拼接并合并音视频后交给下载管理器保存",
  }).catch(e => {
    if (!/single offscreen|already exists/i.test(String(e))) throw e;
  }).finally(() => { creating = null; });
  return creating;
}

async function ensureReady(tries = 60) {
  for (let i = 0; i < tries; i++) {
    try {
      const r = await chrome.runtime.sendMessage({ _to: "offscreen", type: "ping" });
      if (r && r.ok) return true;
    } catch (e) { /* 监听器还没注册好 */ }
    await new Promise(res => setTimeout(res, 150));
  }
  return false;
}

async function forward(msg) {
  await ensureOffscreen();
  if (!(await ensureReady())) return { ok: false, error: "后台执行体未就绪，请再点一次" };
  try {
    const r = await chrome.runtime.sendMessage({ ...msg, _to: "offscreen" });
    return r || { ok: false, error: "后台无响应" };
  } catch (e) {
    return { ok: false, error: String((e && e.message) || e) };
  }
}

chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  if (!msg || typeof msg !== "object") return false;

  // 交给 offscreen 处理的消息不在这里拦截
  if (msg._to === "offscreen") return false;

  // offscreen 请求保存文件 / 同步状态
  if (msg._to === "bg") {
    if (msg.type === "state" && msg.data) {
      const d = msg.data;
      chrome.storage.local.set({
        bf_queue: d.queue || [], bf_login: d.login || null,
        bf_settings: d.settings || {}, bf_current: d.current || "",
      }).then(() => sendResponse({ ok: true }))
        .catch(e => sendResponse({ ok: false, error: String((e && e.message) || e) }));
      return true;
    }
    if (msg.type === "getState") {
      chrome.storage.local.get(["bf_queue", "bf_login", "bf_settings"])
        .then(d => sendResponse({
          ok: true,
          data: { queue: d.bf_queue || [], login: d.bf_login || null, settings: d.bf_settings || {} },
        }))
        .catch(e => sendResponse({ ok: false, error: String((e && e.message) || e) }));
      return true;
    }
    return false;
  }

  // 来自 popup / 右键菜单
  forward(msg)
    .then(r => sendResponse(r))
    .catch(e => sendResponse({ ok: false, error: String((e && e.message) || e) }));
  return true;
});

chrome.runtime.onInstalled.addListener(() => {
  if (!chrome.contextMenus) return;
  chrome.contextMenus.create({
    id: "bf-dl",
    title: "用 BiliFetch 下载（最高画质）",
    contexts: ["link", "page"],
    documentUrlPatterns: ["*://*.bilibili.com/*", "*://*.b23.tv/*"],
  });
});

if (chrome.contextMenus) {
  chrome.contextMenus.onClicked.addListener(async (info, tab) => {
    if (info.menuItemId !== "bf-dl") return;
    const url = info.linkUrl || info.pageUrl || (tab && tab.url) || "";
    try {
      const r = await forward({ type: "enqueue", input: url, preset: "auto", pages: "全部" });
      const ok = r && r.ok && r.data && r.data.added > 0;
      chrome.action.setBadgeBackgroundColor({ color: ok ? "#059669" : "#dc2626" });
      chrome.action.setBadgeText({ text: ok ? "✓" : "!" });
      setTimeout(() => chrome.action.setBadgeText({ text: "" }), 3500);
    } catch (e) {
      chrome.action.setBadgeText({ text: "!" });
    }
  });
}

// 下载进度直接显示在图标角标上
chrome.storage.onChanged.addListener((changes, area) => {
  if (area !== "local" || !changes.bf_queue) return;
  const q = changes.bf_queue.newValue || [];
  const run = q.find(t => t.status === "running");
  if (run) {
    const p = Math.round(run.percent || 0);
    chrome.action.setBadgeBackgroundColor({ color: "#3b82f6" });
    chrome.action.setBadgeText({ text: `${Math.min(999, p)}%` });
  } else {
    chrome.action.setBadgeText({ text: "" });
  }
});
