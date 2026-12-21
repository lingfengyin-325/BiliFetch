// B 站接口封装：登录态、分P、取流
import { wbiQuery, getMixin } from "./wbi.js";

const API = "https://api.bilibili.com";

// dash 中音轨字段可能是对象或数组（如 dash.dolby.audio 为数组）：统一取带宽最高的单条或 null
function pickAudio(v) {
  if (Array.isArray(v)) {
    return v.slice().sort((a, b) => ((b && b.bandwidth) || 0) - ((a && a.bandwidth) || 0))[0] || null;
  }
  return v || null;
}

async function call(path, params, signed, signal, httpRetry = 1) {
  for (let attempt = 0; ; attempt++) {
    const qs = signed ? await wbiQuery(params) : new URLSearchParams(params).toString();
    const r = await fetch(`${API}${path}?${qs}`, { credentials: "include", cache: "no-store", signal });
    if ((r.status === 412 || r.status === 429) && attempt < httpRetry) {
      try { if (r.body && typeof r.body.cancel === "function") await r.body.cancel(); } catch (e) { /* ignore */ }
      await new Promise(res => setTimeout(res, 800 * (attempt + 1)));   // 风控/限频：有限退避重试
      continue;
    }
    if (!r.ok) throw new Error(`接口 ${path} 返回 HTTP ${r.status}`);
    return r.json();
  }
}

export async function nav(signal) {
  const d = await call("/x/web-interface/nav", {}, false, signal);
  const x = d.data || {};
  return {
    code: d.code,
    isLogin: !!x.isLogin,
    uname: x.uname || "",
    vip: x.vipStatus === 1,
    level: x.level_info?.current_level || 0,
    msg: d.code === 0
      ? (x.isLogin ? `已登录：${x.uname}` : "未登录（最高 480P）")
      : (d.message || "登录态检测失败"),
  };
}

export async function view(key, signal) {
  let params;
  if (typeof key === "string" && /^BV/i.test(key)) params = { bvid: "BV" + key.slice(2) };
  else if (typeof key === "string") params = { aid: Number(String(key).replace(/^av/i, "")) };
  else if (key && key.bvid) params = { bvid: key.bvid };
  else if (key && key.aid != null) params = { aid: Number(key.aid) };
  else throw new Error("无法识别的视频标识");
  const d = await call("/x/web-interface/view", params, false, signal);
  if (d.code !== 0) throw new Error(d.message || `解析失败（${d.code}）`);
  const p = d.data;
  return {
    bvid: p.bvid, title: p.title, cover: p.pic || "",
    uploader: p.owner?.name || "", duration: p.duration || 0,
    pages: (p.pages || []).map(x => ({
      cid: x.cid, page: x.page, part: x.part || "", duration: x.duration || 0,
    })),
  };
}

export async function playurl(bvid, cid, qn = 127, signal) {
  // WBI 密钥每天轮换；缓存过期或签名被拒（code 非 0）时强制刷新一次再试
  for (let attempt = 0; ; attempt++) {
    await getMixin(attempt > 0);
    let d;
    try {
      d = await call("/x/player/wbi/playurl",
        { bvid, cid, qn, fnval: 4048, fourk: 1, platform: "pc" }, true, signal);
    } catch (e) {
      // HTTP 412/429 可能因 WBI 轮换：强制刷新 mixin 后再试一次
      if (attempt === 0 && /HTTP (412|429)/.test(String((e && e.message) || ""))) continue;
      throw e;
    }
    if (d.code === 0) {
      const da = d.data || {};
      const dash = da.dash || {};
      return {
        quality: da.quality,
        accept: da.accept_quality || [],
        video: dash.video || [],
        audio: dash.audio || [],
        duration: (dash.duration || da.timelength / 1000) || 0,
        dash: !!dash.video,
        flac: pickAudio(dash.flac?.audio),
        dolby: pickAudio(dash.dolby?.audio),
        durl: (da.durl || []).map(u => ({ url: u.url, backup_url: u.backup_url || u.backupUrl,
          size: u.size, length: u.length })),
      };
    }
    if (attempt === 0) {
      const msg = String(d.message || d.msg || "");
      // 跨日 WBI 轮换/风控/限频：强制刷新 mixin 再试一次（412/403/429 及常见拦截文案）
      if (/签名|sign|wbi|风控|拦截|权限|频繁|412|403|429/i.test(msg)
          || [-412, -403, -509, -799].includes(Number(d.code))) continue;
    }
    throw new Error(d.message || `取流失败（${d.code}）`);
  }
}
