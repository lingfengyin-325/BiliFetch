const $ = id => document.getElementById(id);
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));

function send(type, payload) {
  return new Promise(res => {
    chrome.runtime.sendMessage(Object.assign({ type }, payload || {}), r => {
      res(r || { ok: false, error: "后台无响应" });
    });
  });
}
function hint(msg) { $("hint").textContent = msg; }
function setSvc(cls, text) { $("svc").className = "dot " + cls; $("svctxt").textContent = text; }

function paintLogin(l) {
  if (!l) return;
  const exp = l.expire ? new Date(l.expire * 1000) : null;
  const expTxt = exp ? ` · 至 ${exp.getMonth() + 1}/${exp.getDate()}` : "";
  $("logintxt").textContent = l.ok
    ? `已登录：${l.uname || ""}${l.vip ? "（大会员）" : ""}${expTxt}`
    : "未登录 / 登录态过期";
  $("btnSync").style.display = l.ok ? "none" : "";
}

function showOffline(err) {
  const box = $("offline");
  box.style.display = "block";
  box.innerHTML = `本地服务未连接或未配对${err ? "（" + esc(err) + "）" : ""}。<br>
    打开 <b>BiliFetch 控制台</b>（默认 <code>http://127.0.0.1:8765/</code>），复制页脚“轻量插件配对码”填入下方，
    再点「配对并连接」。<b>配对前扩展不会发送登录态或令牌。</b><br>
    <button class="mini" id="btnRetry">重试连接</button>`;
  $("btnRetry").onclick = init;
  $("btnDl").disabled = true;
  $("btnProbe").disabled = true;
}

async function detectTab() {
  try {
    const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
    const url = (tab && tab.url) || "";
    try {
      const u = new URL(url);
      const host = u.hostname.toLowerCase();
      const loopback = host === "127.0.0.1" || host === "localhost" || host === "::1" || host === "[::1]";
      const lanIp = /^\d{1,3}(?:\.\d{1,3}){3}$/.test(host);
      const tk = u.searchParams.get("token") || "";
      if (/^https?:$/.test(u.protocol) && tk && u.pathname === "/" && (loopback || lanIp)) {
        // 只预填地址与配对码，绝不自动配对：URL 中的 token 由页面自己提供，不能当身份凭证；
        // 必须由用户确认页面来源后手动点击「配对并连接」。
        $("api").value = u.origin;
        $("token").value = tk;
        hint("已从当前页面预填服务地址与配对码；请确认这是你自己启动的 BiliFetch 控制台，再点「配对并连接」。");
        return;
      }
    } catch (e) { /* 不是可解析 URL 就继续常规检测 */ }
    if (/bilibili\.com\/video\//.test(url) || /b23\.tv/.test(url)) {
      $("url").value = url;
      const m = /[?&]p=(\d+)/.exec(url);
      if (m) $("pages").value = m[1];
      hint("已识别当前页面，可直接下载。");
    } else if (url) {
      hint("当前页面不是 B 站视频，可粘贴链接或 BV 号。");
    }
  } catch (e) { /* 无 tabs 权限时忽略 */ }
}

async function init() {
  setSvc("wait", "连接中…");
  $("offline").style.display = "none";
  $("btnDl").disabled = false;
  $("btnProbe").disabled = false;

  await detectTab();
  const info = await send("apiInfo");
  if (!info.ok) {
    setSvc("off", "未配对");
    showOffline(info.error || "尚未配对本地服务");
    return;
  }
  const ping = await send("ping");
  if (!ping.ok) { setSvc("off", "服务未启动"); showOffline(ping.error); return; }
  setSvc("on", "服务在线");
  const api = (info.data && info.data.api) || "";
  if (api) {
    // 令牌模式下由后台构造带 ?token= 的控制台地址，避免链接必然 401
    $("openConsole").href = (info.data && info.data.consoleUrl) || (api + "/");
    $("openConsole").textContent = api.replace(/^https?:\/\//, "");
    if (!$("api").value) $("api").value = api;
  }
  if (ping.data && ping.data.output_dir) $("outdir").textContent = ping.data.output_dir;

  const st = await send("state");
  if (st.ok) {
    paintLogin(st.data.login);
    if (st.data.output_dir) $("outdir").textContent = st.data.output_dir;
  }
}

$("btnPair").onclick = async () => {
  const code = $("token").value.trim();
  const api = $("api").value.trim();
  if (!code) return hint("请先打开控制台，把页脚“轻量插件配对码”复制到输入框");
  if (api) {
    let u;
    try { u = new URL(api); } catch (e) { return hint("服务地址格式应为 http://主机:端口"); }
    if (!/^https?:$/.test(u.protocol)) return hint("服务地址需以 http:// 或 https:// 开头");
    const host = u.hostname.toLowerCase();
    if (host === "::1" || host === "[::1]") {
      return hint("暂不支持 IPv6 地址作为服务地址，请改用 127.0.0.1 / localhost 或局域网 IPv4 地址");
    }
    // 仅 http 的 127.0.0.1 / localhost 由基础 host_permissions 覆盖；
    // 其它地址（含 https 回环）须由用户点击后按 origin 申请可选权限（match pattern 不含端口）
    const builtin = u.protocol === "http:" && (host === "127.0.0.1" || host === "localhost");
    if (!builtin) {
      const pat = `${u.protocol}//${host}/*`;
      try {
        if (!chrome.permissions) return hint("当前浏览器不支持按地址申请权限，无法访问自定义服务地址");
        const ok = await chrome.permissions.request({ origins: [pat] });
        if (!ok) return hint("未授权访问该服务地址，已取消配对：" + u.origin);
      } catch (e) {
        return hint("无法申请访问权限（" + pat + "）：" + String((e && e.message) || e));
      }
    }
  }
  $("btnPair").disabled = true;
  hint("正在校验服务身份并配对…");
  const r = await send("pair", { api, code });
  $("btnPair").disabled = false;
  if (!r.ok) { setSvc("off", "配对失败"); return hint("配对失败：" + r.error); }
  await init();
  hint("配对成功：" + String(r.data.api || "").replace(/^https?:\/\//, "")
    + (r.data.authRequired ? "（令牌模式，已同步访问令牌）" : ""));
};

$("btnSync").onclick = async () => {
  hint("正在同步登录态…");
  const r = await send("session");
  if (r.ok) { paintLogin(r.data); hint(`登录态已同步：${r.data.uname || "已登录"}`); }
  else hint("同步失败：" + r.error);
};

$("btnProbe").onclick = async () => {
  const url = $("url").value.trim();
  if (!url) return hint("请先填入链接");
  $("btnProbe").disabled = true;
  hint("解析中…");
  const r = await send("probe", { url, preset: $("preset").value });
  $("btnProbe").disabled = false;
  if (!r.ok) return hint("解析失败：" + r.error);
  const d = r.data;
  const top = (d.options || []).find(o => o.format_id === d.default_format);
  const pn = d.playlist ? ` · 共 ${d.playlist.length} P` : "";
  hint(`${(d.title || "").slice(0, 26)}${pn}\n默认：${top ? top.label : "-"}`
    + (d.notes && d.notes.length ? "\n" + d.notes[0] : ""));
};

$("btnDl").onclick = async () => {
  const url = $("url").value.trim();
  if (!url) return hint("请先填入链接");
  const preset = $("preset").value;
  const pages = $("pages").value.trim();   // 留空：服务端尊重 URL ?p=N；填“全部”才强制全选
  $("btnDl").disabled = true;
  hint("正在同步登录态并加入队列…");
  const r = await send("download", { url, preset, pages });
  $("btnDl").disabled = false;
  if (!r.ok) return hint("下载失败：" + r.error);
  const n = (r.data.created || []).filter(c => !c.dup).length;
  const dup = (r.data.created || []).length - n;
  hint(`已加入 ${n} 个任务` + (dup ? `（${dup} 个重复已忽略）` : "")
    + `，可在完整控制台看进度。`);
  if (r.data.login) paintLogin(r.data.login);
};

init();
