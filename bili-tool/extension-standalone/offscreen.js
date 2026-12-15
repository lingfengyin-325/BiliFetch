// 下载执行体：跑在 offscreen 文档里，避免 service worker 被回收中断长任务
import { nav, view, playurl } from "./lib/bili.js";
import { download } from "./lib/dl.js";
import { mux, concat } from "./lib/mux.js";

const QN_NAME = { 127: "8K", 126: "杜比视界", 125: "HDR", 120: "4K", 116: "1080P60",
  112: "1080P+高码率", 80: "1080P", 74: "720P60", 64: "720P", 32: "480P", 16: "360P" };
const VIP_QN = new Set([74, 112, 116, 120, 125, 126, 127]);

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
const sanitize = (s, n = 90) => String(s || "").replace(/[\\/:*?"<>|\r\n\t]+/g, " ")
  .replace(/\s+/g, " ").trim().slice(0, n) || "video";
const hOf = f => Math.min(f.width || 0, f.height || 0);
const hasCodec = (f, c) => String(f.codecs || "").toLowerCase().includes(c);
const estSize = (f, dur) => Math.round((f.bandwidth || 0) / 8 * (dur || 0));

function selectStreams(info, preset) {
  const vids = (info.video || []).slice();
  const auds = (info.audio || []).slice();
  const notes = [];
  const bestAudio = () => {
    if (!auds.length) return null;
    const aac = auds.filter(a => hasCodec(a, "mp4a"));
    return (aac.length ? aac : auds).sort((a, b) => (b.bandwidth || 0) - (a.bandwidth || 0))[0];
  };
  if (preset === "audio") {
    const a = bestAudio();
    return a ? { audio: a, video: null, label: "仅音频", notes: ["只下载音频轨"] }
      : { audio: null, video: null, label: "", notes: ["该视频没有音频轨"] };
  }
  if (!vids.length) return { video: null, audio: bestAudio(), label: "", notes: ["该视频没有可用的视频流"] };

  let cand = vids;
  const cap = { "1080p_high": 1080, "1080p": 1080, "720p": 720 }[preset];
  if (cap) cand = vids.filter(f => hOf(f) <= cap);
  if (!cand.length) cand = vids;

  const sorters = {
    auto: (a, b) => (hOf(b) - hOf(a)) || ((b.bandwidth || 0) - (a.bandwidth || 0)),
    "1080p_high": (a, b) => ((VIP_QN.has(b.id) ? 1 : 0) - (VIP_QN.has(a.id) ? 1 : 0))
      || ((b.bandwidth || 0) - (a.bandwidth || 0)),
    "1080p": (a, b) => ((hasCodec(b, "avc") ? 1 : 0) - (hasCodec(a, "avc") ? 1 : 0))
      || (hOf(b) - hOf(a)),
    "720p": (a, b) => ((hOf(b) - hOf(a)) || ((b.bandwidth || 0) - (a.bandwidth || 0))),
  };
  const v = cand.slice().sort(sorters[preset] || sorters.auto)[0];

  const h = hOf(v), mbps = Math.round((v.bandwidth || 0) / 1000);
  const label = `${QN_NAME[v.id] || h + "P"}·${mbps}kbps`;
  if (cap && h < cap) {
    notes.push(`无法达到 ${cap}P：最高仅 ${h}P`
      + (login && !login.isLogin ? "（未登录，游客最高 480P）" : "（该视频未提供更高档）"));
  }
  if (preset === "1080p_high" && h === 1080 && !VIP_QN.has(v.id)) {
    const hasHigh = vids.some(f => hOf(f) === 1080 && VIP_QN.has(f.id));
    if (!hasHigh) notes.push("该视频没有 1080P 高码率档，已用 1080P 最高码率");
    else if (login && !login.vip) notes.push("1080P 高码率为大会员专享，当前账号非会员，已回退");
  }
  if (VIP_QN.has(v.id) && login && !login.vip) notes.push("所选为大会员画质，非会员可能被降级");
  if (!notes.length) notes.push(`已选择 ${label}`);
  return { video: v, audio: bestAudio(), label, notes };
}

async function saveFile(blob, filename) {
  const url = URL.createObjectURL(blob);
  try {
    const a = document.createElement("a");
    a.href = url;
    a.download = filename;         // 由 anchor 决定文件名（Chrome 会采用）
    document.body.appendChild(a);
    a.click();
    a.remove();
    return { mode: "anchor" };
  } catch (e) {
    return { mode: "none", error: String((e && e.message) || e) };
  } finally {
    setTimeout(() => URL.revokeObjectURL(url), 180000);
  }
}

async function perform(task, ctl) {
  task.phase = "解析";
  persist();
  const v = await view(task.bvid);
  const page = v.pages.find(p => p.page === task.page) || v.pages[0];
  if (!page) throw new Error("未找到该分 P");
  task.title = v.pages.length > 1 ? `${v.title} P${page.page}` : v.title;
  task.uploader = v.uploader;
  task.duration = page.duration || v.duration;
  persist();

  task.phase = "取流";
  const info = await playurl(task.bvid, page.cid, 127);
  const sel = selectStreams(info, task.preset);
  if (!sel.video && !sel.audio) throw new Error("没有可用的媒体流（可能需大会员/付费或已失效）");
  task.quality = sel.label;
  task.notes = sel.notes;
  task.needMux = !!(sel.video && sel.audio);
  const ev = sel.video ? estSize(sel.video, task.duration) : 0;
  const ea = sel.audio ? estSize(sel.audio, task.duration) : 0;
  task.total = ev + ea || null;
  task.downloaded = 0;
  task.percent = 0;
  persist();

  const ac = new AbortController();
  ctl.ac = ac;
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
    vres = await download(sel.video.baseUrl || sel.video.base_url, {
      signal: ac.signal, connections: settings.connections, retries: 3,
      onProgress: b => { vGot = b; tick(vGot + aGot); },
    });
  }
  if (sel.audio) {
    task.phase = sel.video ? "下载音频" : "下载音频";
    ares = await download(sel.audio.baseUrl || sel.audio.base_url, {
      signal: ac.signal, connections: Math.min(4, settings.connections), retries: 3,
      onProgress: b => { aGot = b; tick(vGot + aGot); },
    });
  }
  if (ac.signal.aborted) throw new DOMException("已取消", "AbortError");

  task.phase = "合并";
  task.speed = 0; task.eta = null;
  persist();

  const name = `${sanitize(task.title)}[${sanitize(task.quality, 24)}]`;
  let blob;
  if (task.preset === "audio" || !sel.video) {
    const a = ares;
    blob = new Blob(a.chunks || [], { type: "audio/mp4" });
    var filename = `${settings.prefix || ""}${name}.m4a`;
  } else {
    const vbuf = vres.chunks ? concat(vres.chunks, vres.size) : vres.chunks;
    const abuf = ares ? (ares.chunks ? concat(ares.chunks, ares.size) : ares.chunks) : null;
    const merged = abuf ? mux(vbuf, abuf) : vbuf;
    blob = new Blob([merged], { type: "video/mp4" });
    var filename = `${settings.prefix || ""}${name}.mp4`;
  }
  const sizeMb = blob.size / 1048576;
  task.phase = `保存 ${sizeMb.toFixed(1)}MB`;
  persist();
  const res = await saveFile(blob, filename);
  task.file = filename;
  task.saveMode = res.mode;
  if (res.error) task.saveError = res.error;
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
        task.status = "done"; task.phase = "已完成"; task.percent = 100;
        task.speed = 0; task.eta = null; task.finishedAt = Date.now();
        persist(true);
        return;
      } catch (e) {
        if (ctl.aborted) throw e;
        if (attempt >= settings.retries) throw e;
        task.phase = `重试 ${attempt + 1}/${settings.retries}`;
        task.error = String(e.message || e);
        persist(true);
        await sleep(1500 * (attempt + 1));
      }
    }
  } catch (e) {
    const canceled = ctl.aborted || (e && e.name === "AbortError");
    task.status = canceled ? "canceled" : "failed";
    task.phase = canceled ? "已取消" : "失败";
    task.error = canceled ? "" : String((e && e.message) || e);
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
function parsePages(spec, total) {
  const s = String(spec || "全部").trim().toLowerCase();
  if (!s || s === "全部" || s === "all" || s === "*") {
    return Array.from({ length: total }, (_, i) => i + 1);
  }
  const out = new Set();
  for (const tok of s.split(/[,，、;；\s]+/)) {
    const t = tok.replace(/^(p|第)/i, "").replace(/p$/i, "").trim();
    if (!t) continue;
    const m = /^(\d+)\s*[-~至到]\s*(\d+)?$/.exec(t);
    if (m) {
      const a = Number(m[1]), b = m[2] ? Number(m[2]) : total;
      for (let i = Math.min(a, b); i <= Math.max(a, b); i++) out.add(i);
    } else if (/^\d+$/.test(t)) out.add(Number(t));
  }
  return [...out].sort((a, b) => a - b).filter(i => i >= 1 && i <= total);
}

function normalizeInput(raw) {
  let u = String(raw || "").trim();
  const m = u.match(/https?:\/\/[^\s"'<>，。、）)]+/);
  if (m) u = m[0];
  let bv = /(BV[0-9A-Za-z]{10})/.exec(u);
  if (bv) return bv[1];
  if (/^bv[0-9a-z]{10}$/i.test(u)) return "BV" + u.slice(2);
  if (/^av\d+$/i.test(u)) return { av: u.toLowerCase() };
  return null;
}

async function enqueue({ input, preset, pages }) {
  const key = normalizeInput(input);
  if (!key) throw new Error("没识别出 BV 号，请粘贴视频链接或 BV 号");
  if (key.av) throw new Error("暂不支持 av 号，请使用 BV 号");
  const bvid = key;
  const v = await view(bvid);
  const want = parsePages(pages, v.pages.length);
  if (!want.length) throw new Error(`分 P 选择无效（共 ${v.pages.length} P）`);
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
      if (t.status === "queued") { t.status = "canceled"; t.phase = "已取消"; t.finishedAt = Date.now(); }
      const ctl = ctls.get(t.id);
      if (ctl) { ctl.aborted = true; ctl.ac?.abort(); }
      persist(true);
      sendResponse({ ok: true, data: { canceled: true } });
      return false;
    }
    case "retry": {
      const t = queue.find(x => x.id === msg.id);
      if (!t) { sendResponse({ ok: false, error: "任务不存在" }); return false; }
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
      settings = { ...settings, ...msg.settings };
      persist(true);
      sendResponse({ ok: true, data: settings });
      return false;
    }
    case "probe": {
      reply((async () => {
        const key = normalizeInput(msg.input);
        if (!key || key.av) throw new Error("没识别出 BV 号");
        const v = await view(key);
        const info = await playurl(key, v.pages[0].cid, 127);
        const sel = selectStreams(info, msg.preset || settings.preset);
        return {
          title: v.title, pages: v.pages.length,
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
