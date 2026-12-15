// BiliFetch 扩展后台：读本机浏览器 Cookie → 交给本地服务下载
const API = "http://127.0.0.1:8765";

async function apiFetch(path, body) {
  const res = await fetch(API + path, {
    method: body === undefined ? "GET" : "POST",
    headers: { "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
  return data;
}

// 关键一步：扩展有 cookies 权限，可直接读到 HttpOnly 的登录 Cookie
async function collectCookies() {
  const list = await chrome.cookies.getAll({ domain: "bilibili.com" });
  return list.map(c => ({
    name: c.name, value: c.value, domain: c.domain, path: c.path,
    expirationDate: c.expirationDate, hostOnly: c.hostOnly, secure: c.secure,
  }));
}

async function syncSession() {
  const cookies = await collectCookies();
  if (!cookies.some(c => c.name === "SESSDATA" && c.value)) {
    throw new Error("这个浏览器还没登录 B 站，请先登录 bilibili.com");
  }
  const r = await apiFetch("/api/session/import", { cookies });
  return r;
}

function normalizeUrl(raw) {
  let u = String(raw || "").trim();
  const m = u.match(/https?:\/\/[^\s"'<>，。、）)]+/);
  if (m) u = m[0];
  if (/^bv[0-9a-z]{10}$/i.test(u)) return "https://www.bilibili.com/video/BV" + u.slice(2);
  if (/^av\d+$/i.test(u)) return "https://www.bilibili.com/video/" + u.toLowerCase();
  return u;
}

async function download({ url, preset, pages }) {
  const target = normalizeUrl(url);
  if (!target) throw new Error("没有拿到视频链接");
  const sess = await syncSession();        // 先同步登录态，确保会员画质生效
  const r = await apiFetch("/api/tasks", {
    input: target,
    preset: preset || "auto",
    pages: pages || "全部",
  });
  return { created: r.created, login: sess.login };
}

function flash(text, ok) {
  chrome.action.setBadgeBackgroundColor({ color: ok ? "#059669" : "#dc2626" });
  chrome.action.setBadgeText({ text: ok ? "✓" : "!" });
  setTimeout(() => chrome.action.setBadgeText({ text: "" }), 4000);
}

chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  const done = p => p.then(v => sendResponse({ ok: true, data: v }))
    .catch(e => sendResponse({ ok: false, error: String((e && e.message) || e) }));
  switch (msg && msg.type) {
    case "ping": done(apiFetch("/api/ping")); break;
    case "state": done(apiFetch("/api/state")); break;
    case "session": done(syncSession().then(r => r.login)); break;
    case "probe": done((async () => {
      await syncSession().catch(() => {});
      return apiFetch("/api/probe", { input: normalizeUrl(msg.url) });
    })()); break;
    case "download": done(download(msg)); break;
    default: sendResponse({ ok: false, error: "未知指令" });
  }
  return true;   // 异步响应
});

chrome.runtime.onInstalled.addListener(() => {
  chrome.contextMenus.create({
    id: "bilifetch-dl",
    title: "用 BiliFetch 下载（最高画质）",
    contexts: ["link", "page"],
    documentUrlPatterns: ["*://*.bilibili.com/*"],
  });
});

chrome.contextMenus.onClicked.addListener(async (info, tab) => {
  if (info.menuItemId !== "bilifetch-dl") return;
  const url = info.linkUrl || info.pageUrl || (tab && tab.url);
  try {
    await download({ url, preset: "auto", pages: "全部" });
    flash("", true);
  } catch (e) {
    flash("", false);
  }
});
