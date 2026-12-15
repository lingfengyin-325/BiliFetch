const $ = id => document.getElementById(id);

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
  box.innerHTML = `本地服务未运行${err ? "（" + err + "）" : ""}。<br>
    请双击工具目录里的 <b>一键启动.bat</b>，再点下面按钮重试。
    <br><button class="mini" id="btnRetry">重试连接</button>`;
  $("btnRetry").onclick = init;
  $("btnDl").disabled = true;
  $("btnProbe").disabled = true;
}

async function detectTab() {
  try {
    const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
    const url = (tab && tab.url) || "";
    if (/bilibili\.com\/video\//.test(url) || /b23\.tv/.test(url)) {
      $("url").value = url;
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

  const ping = await send("ping");
  if (!ping.ok) { setSvc("off", "服务未启动"); showOffline(ping.error); return; }
  setSvc("on", "服务在线");
  $("outdir").textContent = (ping.data && ping.data.output_dir) || "";

  const st = await send("state");
  if (st.ok) paintLogin(st.data.login);
  await detectTab();
}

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
  const r = await send("probe", { url });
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
  const pages = $("pages").value.trim() || "全部";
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
