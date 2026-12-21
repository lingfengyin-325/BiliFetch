// BiliFetch 轻量插件后台：读取浏览器 Cookie → 交给本地服务下载
// 安全模型：必须用控制台页脚显示的“配对码”配对成功（HMAC-SHA256 挑战验证服务端确实持有该码）后，
// 才允许向该服务发送 B 站 Cookie / 访问令牌；伪造的本机服务无法通过校验，收不到任何凭据。
const DEFAULT_PORT_START = 8765;
const DEFAULT_PORT_SPAN = 12;
const CODE_RE = /^[A-Za-z0-9_-]{16,128}$/;
let API = "";
let TOKEN = "";
let PAIR = "";
let verified = false;
let verifiedAt = 0;
let probing = null;

async function storageGet(keys) {
  try { return (await chrome.storage.local.get(keys)) || {}; } catch (e) { return {}; }
}

function randNonce() {
  const a = new Uint8Array(16);
  crypto.getRandomValues(a);
  return Array.from(a, b => b.toString(16).padStart(2, "0")).join("");
}

async function hmacHex(secret, msg) {
  const enc = new TextEncoder();
  const key = await crypto.subtle.importKey("raw", enc.encode(secret),
    { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
  const sig = await crypto.subtle.sign("HMAC", key, enc.encode(msg));
  return Array.from(new Uint8Array(sig), b => b.toString(16).padStart(2, "0")).join("");
}

async function pingBase(base) {
  const url = String(base || "").replace(/\/+$/, "") + "/api/ping";
  try {
    const r = await fetch(url, { cache: "no-store" });
    if (!r.ok) return null;
    const j = await r.json();
    return j && j.app === "BiliFetch" ? j : null;
  } catch (e) {
    return null;
  }
}

// 挑战应答：/api/pair?nonce=...&ext=<自身扩展ID>&proof=HMAC(配对码, nonce+":ext:"+ext)
// 服务端返回 HMAC(配对码, nonce)；本地计算一致才认为对方真的持有配对码（不是伪造服务）
async function verifyServer(base, secret) {
  if (!CODE_RE.test(secret)) return false;
  try {
    const nonce = randNonce();
    const ext = chrome.runtime.id;
    const proof = await hmacHex(secret, nonce + ":ext:" + ext);
    const u = `${String(base).replace(/\/+$/, "")}/api/pair?nonce=${nonce}`
      + `&ext=${encodeURIComponent(ext)}&proof=${proof}`;
    const r = await fetch(u, { cache: "no-store" });
    if (!r.ok) return false;
    const j = await r.json().catch(() => null);
    if (!j || j.app !== "BiliFetch" || j.v !== 1 || typeof j.mac !== "string") return false;
    const want = await hmacHex(secret, nonce);
    return j.mac.toLowerCase() === want;
  } catch (e) {
    return false;
  }
}

async function pairWith({ api, code }) {
  code = String(code || "").trim();
  if (!CODE_RE.test(code)) {
    throw new Error("配对码格式不对：应为 16-128 位字母数字/_-（从控制台页脚“轻量插件配对码”复制）");
  }
  const base = String(api || "").trim().replace(/\/+$/, "");
  if (base && !/^https?:\/\/[^\s/]+(?::\d+)?$/i.test(base)) {
    throw new Error("服务地址格式应为 http://主机:端口");
  }
  const cands = [];
  if (base) {
    cands.push(base);
  } else {
    const saved = await storageGet(["bf_api"]);
    if (saved.bf_api) cands.push(String(saved.bf_api).replace(/\/+$/, ""));
    for (let p = DEFAULT_PORT_START; p < DEFAULT_PORT_START + DEFAULT_PORT_SPAN; p++) {
      cands.push(`http://127.0.0.1:${p}`);
    }
  }
  let matched = null;
  for (const b of [...new Set(cands)]) {
    if (!(await pingBase(b))) continue;
    if (await verifyServer(b, code)) { matched = b; break; }
  }
  if (!matched) {
    throw new Error("配对失败：未找到持有该配对码的 BiliFetch 服务（请确认服务在运行、配对码复制正确）");
  }
  const ping = (await pingBase(matched)) || {};
  API = matched;
  PAIR = code;
  // 切换服务时不沿用旧令牌：只有服务声明 auth_required 才把配对码（=访问令牌）同时存为令牌
  TOKEN = ping.auth_required ? code : "";
  verified = true;
  verifiedAt = Date.now();
  await chrome.storage.local.set({ bf_api: API, bf_pair: PAIR, bf_token: TOKEN });
  return { api: API, authRequired: !!ping.auth_required };
}

async function ensureApi() {
  if (API && verified && Date.now() - verifiedAt < 60000) return API;
  if (probing) return probing;
  probing = (async () => {
    const saved = await storageGet(["bf_api", "bf_pair", "bf_token"]);
    PAIR = PAIR || saved.bf_pair || "";
    if (!PAIR) {
      throw new Error("尚未与本地服务配对：请在控制台页脚复制“轻量插件配对码”，填入扩展弹窗后点“配对并连接”");
    }
    if (!CODE_RE.test(PAIR)) throw new Error("已保存的配对码格式无效，请重新配对");
    const cands = [];
    if (saved.bf_api) cands.push(String(saved.bf_api).replace(/\/+$/, ""));
    for (let p = DEFAULT_PORT_START; p < DEFAULT_PORT_START + DEFAULT_PORT_SPAN; p++) {
      cands.push(`http://127.0.0.1:${p}`);
    }
    let spoof = false;
    for (const b of [...new Set(cands)]) {
      const ping = await pingBase(b);
      if (!ping) continue;
      if (!(await verifyServer(b, PAIR))) { spoof = true; continue; }   // 身份未证明：不发任何凭据
      API = b;
      TOKEN = ping.auth_required ? (saved.bf_token || PAIR) : "";
      verified = true;
      verifiedAt = Date.now();
      return API;
    }
    if (spoof) {
      throw new Error("服务身份校验失败：找到的本机服务不持有配对码（可能是伪造服务），"
        + "已拒绝发送登录态或令牌；请重新配对");
    }
    throw new Error(`未找到本地 BiliFetch 服务（默认探测 ${DEFAULT_PORT_START}-${DEFAULT_PORT_START + DEFAULT_PORT_SPAN - 1}；`
      + "自定义端口请先打开一次控制台页面让扩展自动识别）");
  })().catch(e => { verified = false; throw e; }).finally(() => { probing = null; });
  return probing;
}

async function apiFetch(path, body, retried = false) {
  const base = await ensureApi();
  try {
    const method = body === undefined ? "GET" : "POST";
    const headers = { "Content-Type": "application/json" };
    if (TOKEN) headers["X-BF-Token"] = TOKEN;
    if (PAIR) {
      // 扩展后台带 host_permissions 的 fetch 不发送 Origin：附带配对码 HMAC 签名，证明已配对
      const ts = String(Math.floor(Date.now() / 1000));
      const nonce = randNonce().slice(0, 24);
      const mac = await hmacHex(PAIR, `bf-api\n${method}\n${path}\n${ts}\n${nonce}`);
      headers["X-BF-Pair"] = `${ts}:${nonce}:${mac}`;
    }
    const res = await fetch(base + path, {
      method,
      headers,
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      if (res.status === 401) {
        throw new Error((data.error || "需要访问令牌") + "（配对码即访问令牌；请在扩展弹窗点“配对并连接”重新配对）");
      }
      throw new Error(data.error || `HTTP ${res.status}`);
    }
    return data;
  } catch (e) {
    // 网络层失败（服务重启/换端口）→ 清掉缓存，下次重新校验服务身份
    if (!retried && e instanceof TypeError) {
      API = "";
      verified = false;
      return apiFetch(path, body, true);
    }
    throw e;
  }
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
  await ensureApi();                      // 先通过服务端身份校验，未配对/校验失败不会发送 Cookie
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
    pages: pages || undefined,     // 留空：由服务端尊重 URL ?p=N；显式“全部”才下载全部
  });
  return { created: r.created, login: sess.login };
}

function flash(text, ok) {
  chrome.action.setBadgeBackgroundColor({ color: ok ? "#059669" : "#dc2626" });
  chrome.action.setBadgeText({ text: ok ? "✓" : "!" });
  setTimeout(() => chrome.action.setBadgeText({ text: "" }), 4000);
  try { if (chrome.alarms) chrome.alarms.create("bfClearBadge", { when: Date.now() + 31000 }); } catch (e) { /* ignore */ }
}

if (chrome.alarms) {
  chrome.alarms.onAlarm.addListener(a => {
    if (a.name === "bfClearBadge") chrome.action.setBadgeText({ text: "" });
  });
}

chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  const done = p => p.then(v => sendResponse({ ok: true, data: v }))
    .catch(e => sendResponse({ ok: false, error: String((e && e.message) || e) }));
  switch (msg && msg.type) {
    case "ping":
      done((async () => {
        const api = await ensureApi();
        const r = await apiFetch("/api/ping");
        return { ...r, api };
      })()); break;
    case "state": done(apiFetch("/api/state")); break;
    case "session": done(syncSession().then(r => r.login)); break;
    case "probe": done((async () => {
      await syncSession().catch(() => {});
      return apiFetch("/api/probe", { input: normalizeUrl(msg.url), preset: msg.preset || "auto" });
    })()); break;
    case "download": done(download(msg)); break;
    case "pair": done(pairWith(msg)); break;
    case "apiInfo": done((async () => {
      const api = await ensureApi();
      // 令牌模式下控制台入口需带 ?token=，否则打开即 401；由用户明确点击链接才使用
      const consoleUrl = api + "/" + (TOKEN ? "?token=" + encodeURIComponent(TOKEN) : "");
      return { api, paired: true, consoleUrl };
    })()); break;
    default: sendResponse({ ok: false, error: "未知指令" });
  }
  return true;   // 异步响应
});

chrome.runtime.onInstalled.addListener(() => {
  // 重新安装/更新时先清空已有菜单，避免同 id 重复创建报错
  chrome.contextMenus.removeAll(() => {
    chrome.contextMenus.create({
      id: "bilifetch-dl",
      title: "用 BiliFetch 下载（最高画质）",
      contexts: ["link", "page"],
      documentUrlPatterns: ["*://*.bilibili.com/*"],
    });
  });
});

chrome.contextMenus.onClicked.addListener(async (info, tab) => {
  if (info.menuItemId !== "bilifetch-dl") return;
  const url = info.linkUrl || info.pageUrl || (tab && tab.url);
  try {
    await download({ url, preset: "auto" });
    flash("", true);
  } catch (e) {
    flash("", false);
  }
});
