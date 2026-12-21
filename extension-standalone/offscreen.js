// 下载执行体：跑在 offscreen 文档里，避免 service worker 被回收中断长任务
import { nav, view, playurl } from "./lib/bili.js";
import { download } from "./lib/dl.js";
import { mux, concat } from "./lib/mux.js";
import {
  QN_NAME, VIP_QN, hOf, urlsOf, selectStreams, parsePages, isPlayable,
} from "./lib/select.js";
import { resolveInput } from "./lib/input.js";

const DEFAULT_SETTINGS = {
  prefix: "", preset: "auto", connections: 6, retries: 2,
};
let settings = { ...DEFAULT_SETTINGS };
let queue = [];
let login = null;
let running = false;
const ctls = new Map();
let saveTimer = null;
let currentTaskId = "";

function persist(force = false) {
  // offscreen 文档拿不到 chrome.storage，状态统一交给 background 落盘
  if (saveTimer && !force) return;
  const push = async () => {
    saveTimer = null;
    try {
      await chrome.runtime.sendMessage({
        _to: "bg", type: "state",
        data: { queue, login, settings, current: currentTaskId },
      });
    } catch (e) { /* background 暂时不可达时忽略，下次再推 */ }
  };
  if (force) push();
  else saveTimer = setTimeout(push, 300);
}

const sleep = ms => new Promise(r => setTimeout(r, ms));
const SETTING_PRESETS = ["auto", "1080p_high", "1080p", "720p", "audio"];

function normSettings(inp) {
  const out = {};
  if (!inp || typeof inp !== "object") return out;
  if (typeof inp.prefix === "string") out.prefix = inp.prefix.slice(0, 60);
  if (typeof inp.preset === "string" && SETTING_PRESETS.includes(inp.preset)) out.preset = inp.preset;
  const c = Number(inp.connections);
  if (Number.isFinite(c)) out.connections = Math.max(1, Math.min(16, Math.round(c)));
  const r = Number(inp.retries);
  if (Number.isFinite(r)) out.retries = Math.max(0, Math.min(8, Math.round(r)));
  return out;
}
const sanitize = (s, n = 90) => String(s || "").replace(/[\\/:*?"<>|\r\n\t]+/g, " ")
  .replace(/\s+/g, " ").trim().slice(0, n) || "video";
const estSize = (f, dur) => Math.round((f.bandwidth || 0) / 8 * (dur || 0));

async function downloadAny(fmt, opts) {
  const urls = urlsOf(fmt);
  if (!urls.length) throw new Error("媒体流缺少下载地址");
  let last;
  for (const u of urls) {
    try {
      return await download(u, opts);
    } catch (e) {
      if (opts.signal && opts.signal.aborted) throw e;
      last = e;                     // 主 CDN 403/失效时换 backupUrl 镜像再试
    }
  }
  throw last;
}

async function saveFile(blob, filename) {
  const url = URL.createObjectURL(blob);
  try {
    // 登记“待确认保存” → offscreen 用 anchor 触发下载 → background 用 chrome.downloads
    // onCreated/onChanged 把这次下载绑定到具体 download id，完成/中断都以该 id 的最终记录为准
    const begin = await chrome.runtime.sendMessage({ _to: "bg", type: "beginSave", name: filename, url });
    if (!begin || !begin.ok) throw new Error((begin && begin.error) || "无法开始保存");
    const a = document.createElement("a");
    a.href = url;
    a.download = filename;         // Chrome 以该名字保存到默认下载目录（被改写时下面按实际记录回填）
    document.body.appendChild(a);
    a.click();
    a.remove();
    const r = await chrome.runtime.sendMessage({ _to: "bg", type: "awaitSave", timeoutMs: 180000 });
    if (!r || !r.ok) throw new Error((r && r.error) || "保存未确认");
    return { mode: "anchor+id", id: r.id, path: r.path || "" };
  } finally {
    setTimeout(() => URL.revokeObjectURL(url), 300000);
  }
}

function applySaveResult(task, filename, res) {
  const base = String(res.path || "").split(/[\\/]/).pop();
  const actual = base || filename;
  task.file = actual;
  task.savedPath = res.path || "";
  task.saveMode = res.mode;
  if (actual !== filename && Array.isArray(task.notes) && !task.notes.some(n => n.includes("文件名被浏览器改写"))) {
    task.notes = [...task.notes, `文件名被浏览器改写为：${actual}`];
  }
}

function abortError() { return new DOMException("已取消", "AbortError"); }
function checkAbort(ctl) { if (ctl.aborted) throw abortError(); }

async function perform(task, ctl) {
  const ac = new AbortController();
  ctl.ac = ac;                        // 取消时可通过 ctl.ac.abort() 立即中断在途请求
  const signal = ac.signal;
  checkAbort(ctl);

  task.phase = "解析";
  persist();
  const v = await view(task.bvid, signal);
  checkAbort(ctl);
  const page = v.pages.find(p => p.page === task.page);
  if (!page) throw new Error(`未找到分 P ${task.page}（该视频共 ${v.pages.length} P）`);
  task.title = v.pages.length > 1 ? `${v.title} P${page.page}` : v.title;
  task.uploader = v.uploader;
  task.duration = page.duration || v.duration;
  persist();

  task.phase = "取流";
  const info = await playurl(task.bvid, page.cid, 127, signal);
  checkAbort(ctl);
  const sel = selectStreams(info, task.preset, login);
  if (!isPlayable(sel)) throw new Error("没有可用的媒体流（可能需大会员/付费或已失效）");
  if (sel.single && task.preset === "audio") {
    throw new Error("该视频仅提供合并直链（非 DASH），不支持仅音频保存；请改用视频画质");
  }
  task.quality = sel.label;
  task.notes = sel.notes;
  task.needMux = !!(sel.video && sel.audio);
  const ev = sel.video ? estSize(sel.video, task.duration) : 0;
  const ea = sel.audio ? estSize(sel.audio, task.duration) : 0;
  task.total = ev + ea || null;
  task.downloaded = 0;
  task.percent = 0;
  persist();

  if (sel.single) {
    task.quality = sel.label;
    task.notes = sel.notes;
    task.total = sel.single.size || null;
    task.phase = "下载直链";
    persist();
    const res = await downloadAny(sel.single, {
      signal, connections: settings.connections, retries: 3,
      onProgress: n => {
        task.downloaded = n;
        if (task.total) task.percent = Math.min(99, +(n * 100 / task.total).toFixed(1));
        persist();
      },
    });
    checkAbort(ctl);
    const plain = `${sanitize(task.title)}[${sanitize(task.quality, 24)}]`;
    const filename = `${settings.prefix || ""}${plain}.mp4`;
    const blob = new Blob(res.chunks, { type: "video/mp4" });
    task.phase = `保存 ${(blob.size / 1048576).toFixed(1)}MB`;
    persist();
    const saved = await saveFile(blob, filename);
    applySaveResult(task, filename, saved);
    return;
  }

  const started = Date.now();
  let vGot = 0, aGot = 0, samples = [];
  const tick = (totalGot) => {
    const now = Date.now();
    samples.push([now, totalGot]);
    while (samples.length > 3 && now - samples[0][0] > 2500) samples.shift();
    const [t0, b0] = samples[0];
    const sp = samples.length > 1 ? (totalGot - b0) / Math.max(0.3, (now - t0) / 1000) : 0;
    task.downloaded = totalGot;
    task.speed = sp;
    if (task.total) {
      task.percent = Math.min(99, +(totalGot * 100 / task.total).toFixed(1));
      task.eta = sp > 1 ? (task.total - totalGot) / sp : null;
    }
    persist();
  };

  task.phase = "下载视频";
  let vres = null, ares = null;
  if (sel.video) {
    vres = await downloadAny(sel.video, {
      signal, connections: settings.connections, retries: 3,
      onProgress: b => { vGot = b; tick(vGot + aGot); },
    });
    checkAbort(ctl);
  }
  if (sel.audio) {
    task.phase = "下载音频";
    ares = await downloadAny(sel.audio, {
      signal, connections: Math.min(4, settings.connections), retries: 3,
      onProgress: b => { aGot = b; tick(vGot + aGot); },
    });
    checkAbort(ctl);
  }
  checkAbort(ctl);

  task.phase = "合并";
  task.speed = 0; task.eta = null;
  persist();

  const name = `${sanitize(task.title)}[${sanitize(task.quality, 24)}]`;
  let blob;
  let filename;
  if (task.preset === "audio" || !sel.video) {
    blob = new Blob(ares.chunks, { type: "audio/mp4" });
    filename = `${settings.prefix || ""}${name}.m4a`;
  } else {
    const vbuf = concat(vres.chunks, vres.size);
    const abuf = ares ? concat(ares.chunks, ares.size) : null;
    const merged = abuf ? mux(vbuf, abuf) : vbuf;
    blob = new Blob([merged], { type: "video/mp4" });
    filename = `${settings.prefix || ""}${name}.mp4`;
  }
  checkAbort(ctl);

  const sizeMb = blob.size / 1048576;
  task.phase = `保存 ${sizeMb.toFixed(1)}MB`;
  persist();
  const res = await saveFile(blob, filename);
  applySaveResult(task, filename, res);
}

async function runTask(task) {
  const ctl = { aborted: false, ac: null };
  ctls.set(task.id, ctl);
  currentTaskId = task.id;
  task.status = "running";
  task.startedAt = Date.now();
  task.error = "";
  persist();
  try {
    for (let attempt = 0; ; attempt++) {
      try {
        await perform(task, ctl);
        // M-7：perform 仅在保存完成后返回；保存期间收到的取消不应把已落盘文件标成已取消
        const canceledDuringSave = ctl.aborted;
        task.status = "done"; task.phase = "已完成"; task.percent = 100;
        task.error = ""; task.speed = 0; task.eta = null; task.finishedAt = Date.now();
        if (canceledDuringSave) {
          task.notes = [...(task.notes || []), "文件已在取消前保存完成，按已完成处理（未丢文件）"];
        }
        persist(true);
        return;
      } catch (e) {
        if (ctl.aborted) throw e;
        if (attempt >= settings.retries) throw e;
        task.phase = `重试 ${attempt + 1}/${settings.retries}`;
        task.error = String(e.message || e);
        persist(true);
        await sleep(1500 * (attempt + 1));
        checkAbort(ctl);              // 退避期间被取消：不要重新开跑
      }
    }
  } catch (e) {
    const canceled = ctl.aborted || (e && e.name === "AbortError");
    task.status = canceled ? "canceled" : "failed";
    task.phase = canceled ? "已取消" : "失败";
    task.error = canceled ? "" : String((e && e.message) || e);
    task.speed = 0; task.eta = null;
    task.finishedAt = Date.now();
  } finally {
    ctls.delete(task.id);
    currentTaskId = "";
    persist(true);
  }
}

async function loop() {
  if (running) return;
  running = true;
  try {
    for (;;) {
      const t = queue.find(x => x.status === "queued");
      if (!t) break;
      await runTask(t);
    }
  } finally { running = false; }
}

// ------------------------------------------------------------------ 入队
async function enqueue({ input, preset, pages }) {
  const key = await resolveInput(input);
  if (!key) throw new Error("没识别出视频（支持 BV 号、av 号、B 站链接与 b23.tv 短链）");
  const v = await view(key);
  const bvid = v.bvid;
  const want = parsePages(pages, v.pages.length, key.page || 0);
  const added = [];
  for (const p of want) {
    if (queue.some(t => t.bvid === bvid && t.page === p && ["queued", "running"].includes(t.status))) continue;
    const task = {
      id: Math.random().toString(16).slice(2, 10),
      bvid, page: p,
      title: v.pages.length > 1 ? `${v.title} P${p}` : v.title,
      uploader: v.uploader, duration: v.pages[p - 1]?.duration || v.duration,
      preset: preset || settings.preset,
      status: "queued", phase: "排队中",
      percent: 0, downloaded: 0, total: null, speed: 0, eta: null,
      quality: "", notes: [], file: "", error: "", createdAt: Date.now(),
    };
    queue.push(task);
    added.push(task.id);
  }
  persist(true);
  loop();
  return { added: added.length, total: want.length, pages: want, queue: queue.length };
}

// ------------------------------------------------------------ 消息路由
chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  if (!msg || msg._to !== "offscreen") return false;
  const reply = p => p.then(v => sendResponse({ ok: true, data: v }))
    .catch(e => sendResponse({ ok: false, error: String((e && e.message) || e) }));
  switch (msg.type) {
    case "ping":
      sendResponse({ ok: true, data: { ready: true, running, current: currentTaskId } });
      return false;
    case "state":
      sendResponse({ ok: true, data: { queue, login, settings, running } });
      return false;
    case "enqueue": reply(enqueue(msg)); return true;
    case "login": reply(nav().then(l => { login = l; persist(true); return l; })); return true;
    case "cancel": {
      const t = queue.find(x => x.id === msg.id);
      if (!t) { sendResponse({ ok: false, error: "任务不存在" }); return false; }
      const ctl = ctls.get(t.id);
      if (t.status === "queued") {
        t.status = "canceled"; t.phase = "已取消"; t.finishedAt = Date.now();
      } else if (t.status === "running") {
        if (ctl) { ctl.aborted = true; ctl.ac?.abort(); t.phase = "正在取消…"; }
        else { t.status = "canceled"; t.phase = "已取消"; t.finishedAt = Date.now(); }
      } else {
        sendResponse({ ok: false, error: "任务已结束" });
        return false;
      }
      persist(true);
      sendResponse({ ok: true, data: { canceled: true } });
      return false;
    }
    case "retry": {
      const t = queue.find(x => x.id === msg.id);
      if (!t) { sendResponse({ ok: false, error: "任务不存在" }); return false; }
      if (!["failed", "canceled"].includes(t.status)) {
        sendResponse({ ok: false, error: "任务仍在进行中" });
        return false;
      }
      t.status = "queued"; t.phase = "排队中"; t.error = ""; t.percent = 0;
      t.downloaded = 0; t.speed = 0; t.eta = null; t.finishedAt = null;
      persist(true); loop();
      sendResponse({ ok: true, data: { retried: true } });
      return false;
    }
    case "clear": {
      queue = queue.filter(t => ["queued", "running"].includes(t.status));
      persist(true);
      sendResponse({ ok: true, data: { queue: queue.length } });
      return false;
    }
    case "settings": {
      settings = { ...settings, ...normSettings(msg.settings) };   // 白名单/类型校验，拒绝任意键写入
      persist(true);
      sendResponse({ ok: true, data: settings });
      return false;
    }
    case "probe": {
      reply((async () => {
        const key = await resolveInput(msg.input);
        if (!key) throw new Error("没识别出视频（支持 BV / av / 链接 / 短链）");
        const v = await view(key);
        const pg = v.pages.find(p => p.page === (key.page || 1)) || v.pages[0];
        const info = await playurl(v.bvid, pg.cid, 127);
        const sel = selectStreams(info, msg.preset || settings.preset, login);
        return {
          title: v.title, pages: v.pages.length, current_page: pg.page,
          quality: sel.label, notes: sel.notes,
          options: (info.video || []).map(f => ({
            id: f.id, label: `${QN_NAME[f.id] || hOf(f) + "P"}·${Math.round((f.bandwidth || 0) / 1000)}kbps`,
            h: hOf(f), vip: VIP_QN.has(f.id),
          })).filter((x, i, a) => a.findIndex(y => y.id === x.id) === i),
        };
      })());
      return true;
    }
    default:
      sendResponse({ ok: false, error: "未知指令" });
      return false;
  }
});

// 启动：从 background 取回上次状态（offscreen 用不了 chrome.storage）
(async () => {
  try {
    const r = await chrome.runtime.sendMessage({ _to: "bg", type: "getState" });
    const d = (r && r.data) || {};
    if (d.settings) settings = { ...DEFAULT_SETTINGS, ...d.settings };
    if (Array.isArray(d.queue)) {
      queue = d.queue.map(t => (["queued", "running"].includes(t.status)
        ? { ...t, status: "failed", phase: "已中断", error: "上次下载被中断，可点重试" } : t));
    }
    login = d.login || null;
  } catch (e) { /* 首次安装时无历史状态 */ }
  persist(true);
  nav().then(l => { login = l; persist(true); }).catch(() => {});
})();
