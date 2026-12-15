const $ = id => document.getElementById(id);
const fmt = n => n == null ? "-" : (n > 1048576 ? (n / 1048576).toFixed(1) + "MB" : (n / 1024).toFixed(0) + "KB");
const fmtT = s => {
  if (s == null || !isFinite(s) || s <= 0) return "-";
  s = Math.round(s);
  const m = Math.floor(s / 60), x = s % 60;
  return m + ":" + String(x).padStart(2, "0");
};
const esc = s => String(s ?? "").replace(/[&<>"]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));

let state = { queue: [], login: null, settings: {} };

function send(type, payload) {
  return new Promise(res => {
    chrome.runtime.sendMessage(Object.assign({ type }, payload || {}), r => {
      res(r || { ok: false, error: "后台无响应" });
    });
  });
}

function hint(msg) { $("hint").textContent = msg; }

function paintLogin(l) {
  const el = $("login");
  if (!l) { el.textContent = "登录态未知"; el.className = "pill"; return; }
  el.textContent = l.isLogin ? `${l.uname}${l.vip ? " · 大会员" : ""}` : (l.msg || "未登录");
  el.className = "pill " + (l.isLogin ? "on" : "off");
  el.title = l.msg || "";
}

function renderQueue() {
  const q = state.queue || [];
  $("qcount").textContent = q.length ? `(${q.length})` : "";
  if (!q.length) { $("qlist").innerHTML = '<div class="empty">暂无任务</div>'; return; }
  $("qlist").innerHTML = q.slice().reverse().map(t => {
    const pct = t.percent == null ? null : Math.min(100, t.percent);
    const cls = t.status === "done" ? "done" : t.status === "failed" ? "failed" : "";
    const meta = [];
    if (t.quality) meta.push(`<span class="q">${esc(t.quality)}</span>`);
    if (t.total) meta.push(`<span>${fmt(t.downloaded)}/${fmt(t.total)}</span>`);
    if (t.speed > 0) meta.push(`<span>${fmt(t.speed)}/s</span>`);
    if (t.eta) meta.push(`<span>剩余${fmtT(t.eta)}</span>`);
    const acts = [];
    if (t.status === "queued" || t.status === "running") acts.push(`<button class="mini" data-a="cancel" data-id="${t.id}">取消</button>`);
    if (t.status === "failed" || t.status === "canceled") acts.push(`<button class="mini" data-a="retry" data-id="${t.id}">重试</button>`);
    return `<div class="task">
      <div class="tl">
        <span class="tname" title="${esc(t.title)}">${esc(t.title || t.bvid)}</span>
        <span class="tstate ${t.status}">${esc(t.phase || t.status)}</span>
        <span class="acts">${acts.join("")}</span>
      </div>
      <div class="bar ${cls}"><i style="width:${pct != null ? Math.max(pct, 1) : 0}%"></i></div>
      <div class="tmeta">${meta.join("")}</div>
      ${t.notes && t.notes.length ? `<div class="tnote">${esc(t.notes[0])}</div>` : ""}
      ${t.error ? `<div class="terr">${esc(t.error)}</div>` : ""}
    </div>`;
  }).join("");
}

function render() {
  paintLogin(state.login);
  renderQueue();
  const s = state.settings || {};
  if (document.activeElement !== $("prefix")) $("prefix").value = s.prefix || "";
  if (s.preset) $("preset").value = s.preset;
  const running = (state.queue || []).find(t => t.status === "running");
  $("stat").textContent = running ? `${Math.round(running.percent || 0)}%` : "";
}

async function load() {
  const d = await chrome.storage.local.get(["bf_queue", "bf_login", "bf_settings"]);
  state = { queue: d.bf_queue || [], login: d.bf_login || null, settings: d.bf_settings || {} };
  render();
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  const url = (tab && tab.url) || "";
  if (/bilibili\.com\/video\//.test(url) || /b23\.tv/.test(url)) {
    $("url").value = url;
    const m = /[?&]p=(\d+)/.exec(url);
    if (m) $("pages").value = m[1];
    hint("已识别当前页面。点“加入队列”即可后台下载。");
  }
  send("login");   // 顺便刷新一次登录态
}

chrome.storage.onChanged.addListener((ch, area) => {
  if (area !== "local") return;
  if (ch.bf_queue) state.queue = ch.bf_queue.newValue || [];
  if (ch.bf_login) state.login = ch.bf_login.newValue || null;
  if (ch.bf_settings) state.settings = ch.bf_settings.newValue || {};
  render();
});

$("btnAdd").onclick = async () => {
  const input = $("url").value.trim();
  if (!input) return hint("请先填入链接或 BV 号");
  $("btnAdd").disabled = true;
  hint("解析并入队…");
  const r = await send("enqueue", { input, preset: $("preset").value, pages: $("pages").value.trim() || "全部" });
  $("btnAdd").disabled = false;
  if (!r.ok) return hint("加入失败：" + r.error);
  const d = r.data;
  hint(d.added ? `已加入 ${d.added} 个任务（共 ${d.total} P）` : "这些分 P 已在队列中");
};

$("btnProbe").onclick = async () => {
  const input = $("url").value.trim();
  if (!input) return hint("请先填入链接");
  $("btnProbe").disabled = true;
  hint("解析中…");
  const r = await send("probe", { input, preset: $("preset").value });
  $("btnProbe").disabled = false;
  if (!r.ok) return hint("解析失败：" + r.error);
  const d = r.data;
  const top = (d.options || []).slice(0, 4).map(o => `${o.label}${o.vip ? "(会员)" : ""}`).join(" / ");
  hint(`${(d.title || "").slice(0, 24)}${d.pages > 1 ? `（共 ${d.pages} P）` : ""}\n默认：${d.quality}\n可选：${top}`);
};

$("qlist").addEventListener("click", async e => {
  const b = e.target.closest("button[data-a]");
  if (!b) return;
  const r = await send(b.dataset.a, { id: b.dataset.id });
  if (!r.ok) hint("操作失败：" + r.error);
});

$("btnClear").onclick = async () => {
  const r = await send("clear");
  if (!r.ok) hint("清除失败：" + r.error);
};

$("prefix").onchange = async () => {
  const prefix = $("prefix").value.trim();
  await send("settings", { settings: { prefix } });
  hint(prefix ? `文件名将以「${prefix}」开头` : "已取消文件名前缀");
};

$("preset").onchange = async () => {
  await send("settings", { settings: { preset: $("preset").value } });
};

$("btnOpen").onclick = () => chrome.downloads.showDefaultFolder();

load();
