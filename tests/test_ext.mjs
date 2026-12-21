// 独立插件选流 / 分P / 输入识别 / 无 Range 单流下载的单元测试（无网络）
import assert from "node:assert/strict";
import { selectStreams, parsePages, isPlayable, urlsOf, hOf } from "../extension-standalone/lib/select.js";
import { parseKey, resolveShort, resolveInput } from "../extension-standalone/lib/input.js";
import { download, probe } from "../extension-standalone/lib/dl.js";
import { downloadMatches } from "../extension-standalone/lib/save.js";
import { readFileSync } from "node:fs";

// ---------- R-H2：1080p_high 不应把 720P60 排在 1080P 前面 ----------
{
  const info = {
    video: [
      { id: 80, height: 1080, width: 1920, bandwidth: 3_000_000, codecs: "avc1.640032", baseUrl: "u1" },
      { id: 74, height: 720, width: 1280, bandwidth: 2_000_000, codecs: "hev1.1", baseUrl: "u2" },
    ],
    audio: [],
  };
  const sel = selectStreams(info, "1080p_high", { isLogin: true, vip: true });
  assert.equal(sel.video.id, 80, `1080p_high 应选 1080P(80)，实际 ${sel.video.id}`);
  const info2 = {
    video: [
      { id: 112, height: 1080, width: 1920, bandwidth: 5_000_000, codecs: "avc1", baseUrl: "a" },
      { id: 80, height: 1080, width: 1920, bandwidth: 3_000_000, codecs: "avc1", baseUrl: "b" },
    ],
    audio: [],
  };
  assert.equal(selectStreams(info2, "1080p_high", { isLogin: true, vip: true }).video.id, 112,
    "1080p_high 有 1080P+(112) 时应优先");
}

// ---------- R-H1：非 DASH durl 直链必须可被识别为可播放 ----------
{
  const durlInfo = {
    video: [], audio: [],
    durl: [{ url: "https://cdn.example/single.mp4?x=1", size: 1234 }],
  };
  const sel = selectStreams(durlInfo, "auto", null);
  assert.ok(sel.single && sel.single.url.startsWith("https://cdn"), "durl 应返回 single");
  assert.ok(isPlayable(sel), "perform 的可用性判断必须接受 single 直链（R-H1）");
  assert.deepEqual(urlsOf(sel.single), ["https://cdn.example/single.mp4?x=1"]);
  const selAudio = selectStreams(durlInfo, "audio", null);
  assert.ok(selAudio.single, "仅音频预设遇到纯直链也应带回 single 供上层明确报错");
  assert.ok(selAudio.notes.join(" ").includes("不支持仅音频"), selAudio.notes.join(" "));
}

// ---------- R-L3：仅音频时备注不应被覆盖；FLAC 提示保留 ----------
{
  const info = { video: [], audio: [], flac: { id: 30251, codecs: "fLaC", bandwidth: 900000, baseUrl: "f" } };
  const sel = selectStreams(info, "audio", null);
  const notes = sel.notes.join(" ");
  assert.ok(sel.audio && sel.audio.id === 30251, "应回退到 FLAC 音轨");
  assert.ok(notes.includes("只下载音频轨") && notes.includes("FLAC"), `备注被覆盖: ${notes}`);
  // 非 AAC 编码提示
  const ec = { video: [], audio: [{ id: 30250, codecs: "ec-3", bandwidth: 448000, baseUrl: "d" }] };
  const sel2 = selectStreams(ec, "auto", null);
  assert.ok(sel2.audio && sel2.audio.id === 30250, "无 AAC 时回退到可用音轨");
}

// ---------- R-M3/其它：宽银幕按名义高度；hOf 使用档位 ----------
{
  assert.equal(hOf({ id: 80, width: 1920, height: 816 }), 1080);
  const wide = { video: [{ id: 80, width: 1920, height: 816, bandwidth: 3_000_000, baseUrl: "u" }], audio: [] };
  assert.equal(selectStreams(wide, "1080p", null).video.id, 80, "1920×816 宽银幕不应被 1080p 策略排除");
}

// ---------- R-L1：分P 严格解析 ----------
{
  assert.deepEqual(parsePages("全部", 4, 0), [1, 2, 3, 4]);
  assert.deepEqual(parsePages("全部", 4, 3), [1, 2, 3, 4], "R2-L6：显式“全部”强制全选");
  assert.deepEqual(parsePages("", 4, 3), [3], "留空且 URL ?p=3 时只选 P3");
  assert.deepEqual(parsePages("", 4, 2), [2]);
  assert.deepEqual(parsePages("p2,P4", 4, 0), [2, 4]);
  assert.deepEqual(parsePages("3-", 4, 0), [3, 4]);
  for (const bad of ["3,abc", "1-5", "9", "0", "p"]) {
    assert.throws(() => parsePages(bad, 4), /分P选择无效/, `非法输入 ${bad} 应抛错`);
  }
}

// ---------- R-L2：BV / av 与 ?p= 保留、短链解析 ----------
{
  assert.deepEqual(parseKey("https://www.bilibili.com/video/BV1WWCEzQEVr?p=3"),
    { bvid: "BV1WWCEzQEVr", page: 3 });
  assert.deepEqual(parseKey("av170001"), { aid: 170001 });
  assert.deepEqual(parseKey("BV1WWCEzQEVr"), { bvid: "BV1WWCEzQEVr" });
  const fakeFetch = url => ({
    url: "https://www.bilibili.com/video/BV1WWCEzQEVr?p=2",
    body: { cancel: async () => {} },
  });
  const k = await resolveShort("https://b23.tv/xxxx", fakeFetch);
  assert.equal(k.bvid, "BV1WWCEzQEVr");
  assert.equal(k.page, 2, "短链最终地址上的 ?p= 应保留");

  // 最终地址不含 BV（落地页）时才需要读 canonical / og:url
  const fakeCanonical = () => ({
    url: "https://www.bilibili.com/video/redirected",
    text: async () => '<link rel="canonical" href="https://www.bilibili.com/video/BV1WWCEzQEVr?p=4">',
  });
  const k2 = await resolveShort("https://b23.tv/yyyy", fakeCanonical);
  assert.equal(k2.page, 4, "canonical 链接上的 ?p= 应保留");

  const k3 = await resolveInput("https://b23.tv/zzz?p=5", fakeFetch);
  assert.equal(k3.page, 2, "短链自身带页号时以最终地址为准；最终无页号用短链页号");
  const fakeNoPage = () => ({ url: "https://www.bilibili.com/video/BV1WWCEzQEVr", body: { cancel: async () => {} } });
  const k4 = await resolveInput("https://b23.tv/zzz?p=5", fakeNoPage);
  assert.equal(k4.page, 5, "最终地址无 p 时应回退到短链 URL 的 p");
}

// ---------- P1-5：无 Range 响应统一返回 chunks ----------
{
  const origFetch = globalThis.fetch;
  let calls = 0;
  globalThis.fetch = async (url, opts) => {
    calls++;
    const isProbe = opts && opts.headers && opts.headers.Range;
    if (isProbe) return new Response("x", { status: 200, headers: { "Content-Length": "11" } });
    return new Response("hello world", { status: 200, headers: { "Content-Length": "11" } });
  };
  try {
    const res = await download("http://x/y", { connections: 4 });
    assert.equal(calls, 2, "先探测再单流下载");
    assert.ok(Array.isArray(res.chunks), "无 Range 时也必须返回 chunks 数组");
    const text = Buffer.concat(res.chunks.map(c => Buffer.from(c))).toString();
    assert.equal(text, "hello world");
    assert.equal(res.size, 11);
  } finally {
    globalThis.fetch = origFetch;
  }
}

// ---------- L-5 / R4-M4：Dolby 音轨真实数组形态回退 / 非 AAC 提示 ----------
{
  // 真实 API：dash.dolby.audio 是音轨对象数组
  const info = { video: [], audio: [], dolby: [
    { id: 30250, codecs: "ec-3", bandwidth: 448000, baseUrl: "d1" },
    { id: 30251, codecs: "ec-3", bandwidth: 768000, baseUrl: "d2" },
  ] };
  const sel = selectStreams(info, "auto", null);
  assert.ok(sel.audio && sel.audio.id === 30251, "数组形态应选带宽最高的杜比音轨且返回对象而非数组");
  assert.ok(sel.audio.baseUrl === "d2" && !Array.isArray(sel.audio), "选流结果必须是单个流对象");
  assert.ok(sel.notes.join(" ").includes("杜比"), sel.notes.join(" "));
  // 空数组不应阻止 durl 直链回退，也不应误当成可用音轨
  const emptyArr = { video: [], audio: [], dolby: [], durl: [{ url: "http://x/a.mp4" }] };
  const s2 = selectStreams(emptyArr, "auto", null);
  assert.ok(s2.single && s2.single.url === "http://x/a.mp4", "dolby 为空数组时应回退 durl 直链");
  assert.equal(s2.audio, null);
  // 有 dolby 数组时不能误判为 durl 直链
  const onlyDurl = { video: [], audio: [], dolby: info.dolby, durl: [{ url: "http://x/a.mp4" }] };
  assert.ok(selectStreams(onlyDurl, "auto", null).audio, "有 dolby 不应误判为 durl 直链");
  // 仅音频预设也兼容数组
  const a = selectStreams(info, "audio", null);
  assert.ok(a.audio && a.audio.id === 30251, "audio 预设应从 dolby 数组选对象");
}

// ---------- L-8：输入识别收紧 ----------
{
  assert.deepEqual(parseKey("https://www.bilibili.com/video/bv1WWCEzQEVr?p=2"),
    { bvid: "BV1WWCEzQEVr", page: 2 }, "URL 中小写 bv 前缀应识别并规范为大写 BV");
  let called = false;
  const fakeFetch = () => { called = true; return {}; };
  assert.equal(await resolveInput("https://notb23.tv/abc123", fakeFetch), null,
    "短链域名必须锚定，子串匹配不应触发解析");
  assert.equal(called, false, "非 b23.tv / bili2233.cn 域名不应触发短链请求");
  assert.equal(await resolveInput("https://b23.tv.evil.example/xxxx", fakeFetch), null);
  // 超时：fetch 永不返回时应在 timeoutMs 后返回 null
  const hangFetch = (url, opts) => new Promise((_, rej) => {
    assert.ok(opts && opts.signal, "resolveShort 应向 fetch 传入 AbortSignal");
    opts.signal.addEventListener("abort", () => rej(new Error("aborted")));
  });
  const t0 = Date.now();
  const r = await resolveShort("https://b23.tv/xxxx", hangFetch, 40);
  assert.equal(r, null, "超时应返回 null 而不是挂起");
  assert.ok(Date.now() - t0 < 1500, "超时应及时生效");
}

// ---------- M-1：1080p/1080p_high 选档（720P AVC / 720P60 不得压过 1080P） ----------
{
  const info = {
    video: [
      { id: 64, height: 720, width: 1280, bandwidth: 2_500_000, codecs: "avc1.64001f", baseUrl: "a" },
      { id: 80, height: 1080, width: 1920, bandwidth: 3_000_000, codecs: "hev1.1", baseUrl: "b" },
    ],
    audio: [],
  };
  assert.equal(selectStreams(info, "1080p", null).video.id, 80, "1080p 必须先保分辨率，不能被 720P AVC 抢占");
  const info2 = {
    video: [
      { id: 74, height: 720, width: 1280, bandwidth: 6_000_000, codecs: "hev1.1", baseUrl: "a" },
      { id: 80, height: 1080, width: 1920, bandwidth: 2_000_000, codecs: "avc1", baseUrl: "b" },
    ],
    audio: [],
  };
  assert.equal(selectStreams(info2, "1080p_high", null).video.id, 80, "1080p_high 必须先保分辨率，720P60 高码率不得抢占");
}

// ---------- L-15：仅音频 label / backupUrl 字符串 / L-13 probe 404 取消响应体 ----------
{
  const onlyAudio = { video: [], audio: [{ id: 30280, codecs: "mp4a", bandwidth: 192000, baseUrl: "a" }] };
  assert.equal(selectStreams(onlyAudio, "auto", null).label, "仅音频", "无视频流时 label 应为仅音频");
  assert.deepEqual(urlsOf({ baseUrl: "http://a", backupUrl: "http://b" }), ["http://a", "http://b"],
    "backupUrl 为字符串时应作为单地址而非按字符遍历");
  assert.deepEqual(urlsOf({ baseUrl: "http://a", backupUrl: ["http://b", "http://c"] }),
    ["http://a", "http://b", "http://c"]);

  const origFetch = globalThis.fetch;
  let cancelled = false;
  globalThis.fetch = async () => ({
    ok: false, status: 404, headers: new Headers(),
    body: { cancel: async () => { cancelled = true; } },
  });
  try {
    await assert.rejects(() => probe("http://x/y"), /HTTP 404/);
    assert.equal(cancelled, true, "探测失败也应取消响应体");
    // R-L1：416/405 时探测应取消 body 并返回 ranged=false，让下载回退普通 GET
    for (const st of [416, 405]) {
      let c2 = false;
      globalThis.fetch = async () => ({
        ok: false, status: st, headers: new Headers(),
        body: { cancel: async () => { c2 = true; } },
      });
      const pr = await probe("http://x/y");
      assert.deepEqual(pr, { size: null, ranged: false }, `HTTP ${st} 应回退单流`);
      assert.equal(c2, true);
    }
  } finally {
    globalThis.fetch = origFetch;
  }
}

// ---------- L-19：轻量插件权限地址规范化（静态守卫） ----------
{
  const popup = readFileSync(new URL("../extension/popup.js", import.meta.url), "utf-8");
  assert.ok(popup.includes("暂不支持 IPv6 地址作为服务地址"), "IPv6 服务地址应有明确提示");
  assert.ok(popup.includes('u.protocol === "http:" && (host === "127.0.0.1" || host === "localhost")'),
    "仅 http 回环跳过可选权限申请，https 回环也需申请");
}

// ---------- M-5 / R4-L1：保存归属匹配 ----------
{
  const pending = { url: "blob:chrome-extension://abc/111", name: "标题[1080P].mp4" };
  assert.equal(downloadMatches({ url: "blob:chrome-extension://abc/111", filename: "C://dl//标题[1080P].mp4" }, pending), true);
  assert.equal(downloadMatches({ url: "blob:chrome-extension://abc/222", filename: "C://dl//无关文件.zip" }, pending), false,
    "无关下载（URL 与文件名都不符）不得归因为本次保存");
  assert.equal(downloadMatches({ url: "blob:chrome-extension://abc/111", filename: "C://dl//标题[1080P] (1).mp4" }, pending), true,
    "Chrome 加序号后缀但 URL 相同应匹配");
  assert.equal(downloadMatches({ url: "blob:other/999", filename: "C://dl//标题[1080P].mp4" }, pending), true,
    "完整文件名一致（浏览器重写 blob URL 时）也应匹配");
  assert.equal(downloadMatches({ url: "blob:other/999", filename: "C://dl//标题[1080P].zip" }, pending), false,
    "R4-L1：同主干不同扩展名（.zip vs .mp4）不得误认为本次保存");
}

// ---------- H-3 / M-9 / L-18：Web 控制台关键修复静态守卫 ----------
{
  const web = readFileSync(new URL("../web/index.html", import.meta.url), "utf-8");
  assert.ok(web.includes("outdirDirty = true"), "目录选择/编辑后应标脏，避免 700ms 轮询覆盖");
  assert.ok(web.includes("!outdirDirty && document.activeElement"), "tick 仅在未编辑时同步输出目录");
  assert.ok(web.includes("probedInput !== input"), "输入变更后旧解析结果应失效");
  assert.ok(web.includes("lastFootHtml"), "页脚仅在变化时重建，配对码可选中复制");
  assert.ok(web.includes("lastLogsHtml"), "日志仅在变化时重建并保持滚动位置");
  assert.ok(web.includes("fsBackRoot"), "目录浏览失败应提供返回此电脑入口");
  // R-L15：改为 <head> 注入 window.__BF_CONFIG__，不再依赖占位符字符串替换顺序
  assert.ok(web.includes("window.__BF_CONFIG__"));
  assert.ok(web.includes("const BF_TOKEN = (window.__BF_CONFIG__"));
  assert.ok(web.includes("const BF_PAIR = (window.__BF_CONFIG__"));
  assert.ok(!web.includes("__BF_TOKEN__"), "不应再残留占位符哨兵");
  assert.ok(!web.includes("__BF_PAIR_SECRET__"), "不应再残留配对码占位符哨兵");
}

// ---------- L-7 / M-7 / R4-M3：清单版本与地址权限 ----------
{
  const v1 = JSON.parse(readFileSync(new URL("../extension/manifest.json", import.meta.url), "utf-8"));
  const v2 = JSON.parse(readFileSync(new URL("../extension-standalone/manifest.json", import.meta.url), "utf-8"));
  assert.equal(v1.version, "1.2.3");
  assert.equal(v2.version, "2.1.4");
  assert.ok(!v1.host_permissions.includes("http://*/*") && !v1.host_permissions.includes("https://*/*"),
    "R4-M3：不得默认申请全部 HTTP(S) 站点权限");
  assert.ok(v1.host_permissions.includes("http://127.0.0.1/*") && v1.host_permissions.includes("http://localhost/*"));
  const opt = v1.optional_host_permissions || [];
  assert.ok(opt.includes("http://*/*") && opt.includes("https://*/*"),
    "自定义/局域网/远程服务地址应通过 optional_host_permissions 按需申请");
  assert.ok(v1.permissions.includes("alarms") && v2.permissions.includes("alarms"));
}

console.log("test_ext: all assertions passed");

