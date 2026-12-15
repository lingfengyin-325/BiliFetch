// B 站接口封装：登录态、分P、取流
import { wbiQuery, getMixin } from "./wbi.js";

const API = "https://api.bilibili.com";

async function call(path, params, signed) {
  const qs = signed ? await wbiQuery(params) : new URLSearchParams(params).toString();
  const r = await fetch(`${API}${path}?${qs}`, { credentials: "include", cache: "no-store" });
  if (!r.ok) throw new Error(`接口 ${path} 返回 HTTP ${r.status}`);
  const d = await r.json();
  return d;
}

export async function nav() {
  const d = await call("/x/web-interface/nav", {}, false);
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

export async function view(bvid) {
  const d = await call("/x/web-interface/view", { bvid }, false);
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

export async function playurl(bvid, cid, qn = 127) {
  await getMixin();
  const d = await call("/x/player/wbi/playurl",
    { bvid, cid, qn, fnval: 4048, fourk: 1, platform: "pc" }, true);
  if (d.code !== 0) throw new Error(d.message || `取流失败（${d.code}）`);
  const da = d.data || {};
  const dash = da.dash || {};
  return {
    quality: da.quality,
    accept: da.accept_quality || [],
    video: dash.video || [],
    audio: dash.audio || [],
    duration: (dash.duration || da.timelength / 1000) || 0,
    dash: !!dash.video,
    durl: (da.durl || []).map(u => ({ url: u.url, size: u.size, length: u.length })),
  };
}
