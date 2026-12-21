// service worker：保证 offscreen 存活、转发指令、落地状态
import { downloadMatches } from "./lib/save.js";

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

const sleep = ms => new Promise(r => setTimeout(r, ms));

// ---- 保存确认：anchor 下载 → 绑定 chrome.downloads 的 download id 精确确认 ----
let pendingSave = null;

function finishSave(res) {
  const w = pendingSave;
  if (!w || w.done) return;
  w.done = true;
  w.result = res;
  clearTimeout(w.timer);
  w.resolve(res);
}

function maybeFinishSave() {
  const w = pendingSave;
  if (!w || w.done || w.id == null) return;
  const st = w.state || (w.item && w.item.state) || "";
  if (st === "complete") {
    chrome.downloads.search({ id: w.id }).then(items => {
      const it = items && items[0];
      const path = (it && it.filename) || w.path || (w.item && w.item.filename) || "";
      if (it && it.exists === false) {
        finishSave({ ok: false, error: "下载完成但文件已被移除" });
      } else {
        finishSave({ ok: true, id: w.id, path, exists: it ? it.exists !== false : true });
      }
    }).catch(() => finishSave({ ok: true, id: w.id, path: w.path || "" }));
  } else if (st === "interrupted") {
    finishSave({ ok: false, error: "浏览器中断了保存：" + (w.error || "未知原因") });
  }
}

function beginSave(name, url) {
  if (pendingSave && !pendingSave.done) {
    finishSave({ ok: false, error: "被新的保存请求取代" });
  }
  if (pendingSave) clearTimeout(pendingSave.timer);
  let resolveFn;
  const promise = new Promise(res => { resolveFn = res; });
  pendingSave = {
    name: String(name || ""), url: String(url || ""), id: null, state: "", path: "", item: null,
    error: "", done: false, result: null, promise, resolve: resolveFn,
    timer: setTimeout(() => finishSave({ ok: false, error: "等待浏览器保存超时" }), 330000),
  };
  return pendingSave;
}

if (chrome.downloads && chrome.downloads.onCreated) {
  chrome.downloads.onCreated.addListener(item => {
    const w = pendingSave;
    if (!w || w.done || w.id != null) return;
    // 只认本次保存：Blob URL 精确相等，或文件名与期望名一致；不匹配的无关下载忽略继续等待
    if (!downloadMatches(item, w)) return;
    w.id = item.id;
    w.item = item;
    w.state = item.state || "";
    if (item.filename) w.path = item.filename;
    maybeFinishSave();
  });
  chrome.downloads.onChanged.addListener(delta => {
    const w = pendingSave;
    if (!w || w.done || w.id == null || delta.id !== w.id) return;
    if (delta.state && delta.state.current) w.state = delta.state.current;
    if (delta.filename && delta.filename.current) w.path = delta.filename.current;
    if (delta.error && delta.error.current) w.error = delta.error.current;
    maybeFinishSave();
  });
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
    if (msg.type === "beginSave") {
      beginSave(msg.name, msg.url);
      sendResponse({ ok: true });
      return false;
    }
    if (msg.type === "awaitSave") {
      const w = pendingSave;
      if (!w) { sendResponse({ ok: false, error: "没有进行中的保存" }); return false; }
      const timeoutMs = Math.min(600000, Math.max(5000, Number(msg.timeoutMs) || 180000));
      const guard = setTimeout(() => finishSave({ ok: false, error: "等待浏览器保存超时" }), timeoutMs);
      w.promise.then(res => { clearTimeout(guard); sendResponse(res); });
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
  // 更新/重装时同一 id 已存在会报错，先清空再建
  chrome.contextMenus.removeAll(() => {
    chrome.contextMenus.create({
      id: "bf-dl",
      title: "用 BiliFetch 下载（最高画质）",
      contexts: ["link", "page"],
      documentUrlPatterns: ["*://*.bilibili.com/*", "*://*.b23.tv/*"],
    });
  });
});

let feedbackUntil = 0;
let lastQueueRef = [];
let feedbackTimer = null;

function applyProgressBadge(q) {
  const run = q.find(t => t.status === "running");
  if (run) {
    const p = Math.round(run.percent || 0);
    chrome.action.setBadgeBackgroundColor({ color: "#3b82f6" });
    chrome.action.setBadgeText({ text: `${Math.min(999, p)}%` });
  } else {
    chrome.action.setBadgeText({ text: "" });
  }
}

function showFeedbackBadge(ok) {
  // 反馈角标 3.5s 内不被 storage 进度变化清掉；结束后再按最新队列状态恢复
  feedbackUntil = Date.now() + 3600;
  chrome.action.setBadgeBackgroundColor({ color: ok ? "#059669" : "#dc2626" });
  chrome.action.setBadgeText({ text: ok ? "✓" : "!" });
  if (chrome.alarms) {
    try { chrome.alarms.create("bfClearBadge", { when: Date.now() + 31000 }); } catch (e) { /* ignore */ }
  }
  if (feedbackTimer) clearTimeout(feedbackTimer);
  feedbackTimer = setTimeout(() => {
    feedbackTimer = null;
    feedbackUntil = 0;
    applyProgressBadge(lastQueueRef);
  }, 3650);
}

if (chrome.contextMenus) {
  chrome.contextMenus.onClicked.addListener(async (info, tab) => {
    if (info.menuItemId !== "bf-dl") return;
    const url = info.linkUrl || info.pageUrl || (tab && tab.url) || "";
    try {
      const r = await forward({ type: "enqueue", input: url, preset: "auto" });   // 不传 pages：带 ?p=N 时仅下该页
      showFeedbackBadge(r && r.ok && r.data && r.data.added > 0);
    } catch (e) {
      showFeedbackBadge(false);
    }
  });
}

if (chrome.alarms) {
  chrome.alarms.onAlarm.addListener(a => {
    if (a.name !== "bfClearBadge") return;
    // 仅在没有进行中任务时清角标（运行中角标显示百分比）
    chrome.storage.local.get("bf_queue").then(d => {
      const run = (d.bf_queue || []).find(t => t.status === "running");
      if (!run) chrome.action.setBadgeText({ text: "" });
    }).catch(() => {});
  });
}

// 下载进度直接显示在图标角标上（反馈角标显示期间不覆盖）
chrome.storage.onChanged.addListener((changes, area) => {
  if (area !== "local" || !changes.bf_queue) return;
  const q = changes.bf_queue.newValue || [];
  lastQueueRef = q;
  if (Date.now() < feedbackUntil) return;
  applyProgressBadge(q);
});
