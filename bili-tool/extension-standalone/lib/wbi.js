// WBI 签名：B 站 2023 年起对多数 web 接口强制校验
import { md5 } from "./md5.js";

const MIXIN_IDX = [46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35, 27, 43, 5, 49,
  33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13, 37, 48, 7, 16, 24, 55, 40, 61, 26, 17,
  0, 1, 60, 51, 30, 4, 22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 44, 52];

const TE = new TextEncoder();
let cache = { at: 0, mixin: "" };

function enc(v) {
  return encodeURIComponent(String(v).replace(/[!'()*]/g, ""));
}

export async function getMixin(force = false) {
  if (!force && cache.mixin && Date.now() - cache.at < 3600e3) return cache.mixin;
  const r = await fetch("https://api.bilibili.com/x/web-interface/nav", {
    credentials: "include",
    cache: "no-store",
  });
  if (!r.ok) throw new Error(`获取 WBI 密钥失败（HTTP ${r.status}）`);
  const d = await r.json();
  const img = d?.data?.wbi_img?.img_url;
  const sub = d?.data?.wbi_img?.sub_url;
  if (!img || !sub) throw new Error("获取 WBI 密钥失败：响应缺少 wbi_img");
  const a = img.split("/").pop().split(".")[0];
  const b = sub.split("/").pop().split(".")[0];
  const raw = a + b;
  cache = { at: Date.now(), mixin: MIXIN_IDX.map(i => raw[i]).join("").slice(0, 32) };
  return cache.mixin;
}

export async function wbiQuery(params) {
  const mixin = await getMixin();
  const p = Object.assign({}, params, { wts: Math.round(Date.now() / 1000) });
  const q = Object.keys(p).sort().map(k => `${enc(k)}=${enc(p[k])}`).join("&");
  return `${q}&w_rid=${md5(TE.encode(q + mixin))}`;
}
