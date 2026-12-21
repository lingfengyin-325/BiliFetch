// 选流与分 P 解析（纯函数，可在 Node 中做单元测试）
export const QN_NAME = {
  127: "8K", 126: "杜比视界", 125: "HDR", 120: "4K", 116: "1080P60",
  112: "1080P+高码率", 80: "1080P", 74: "720P60", 64: "720P", 32: "480P", 16: "360P",
};
export const VIP_QN = new Set([74, 112, 116, 120, 125, 126, 127]);
// 与 Python 版 HIGH_BITRATE_QN 语义一致：1080P+ / 1080P60 / HDR / 杜比，不含 720P60(74)
export const HIGH_BITRATE_QN = new Set([112, 116, 125, 126]);
// 清晰度档位名义高度（宽银幕/竖屏不按像素短边误判档位）
export const VQN_HEIGHT = {
  127: 4320, 126: 2160, 125: 2160, 120: 2160, 116: 1080, 112: 1080,
  80: 1080, 74: 720, 64: 720, 32: 480, 16: 360,
};

export function hOf(f) {
  if (!f) return 0;
  const q = Number(f.id);
  if (VQN_HEIGHT[q]) return VQN_HEIGHT[q];
  if (f.height) return Number(f.height);
  const w = Number(f.width || 0);
  return w && f.height ? Math.min(w, f.height) : 0;
}
export const hasCodec = (f, c) => String((f && f.codecs) || "").toLowerCase().includes(c);

export function urlsOf(f) {
  if (!f) return [];
  const out = [];
  const add = u => { if (u && typeof u === "string" && !out.includes(u)) out.push(u); };
  add(f.baseUrl || f.base_url || f.url);
  const backups = (v) => (Array.isArray(v) ? v : (typeof v === "string" && v ? [v] : []));
  for (const u of [...backups(f.backupUrl), ...backups(f.backup_url)]) add(u);
  return out;
}

export function isPlayable(sel) {
  return !!(sel && (sel.video || sel.audio || sel.single));
}

// 选流：返回 {video?, audio?, single?, label, notes}。preset: auto|1080p_high|1080p|720p|audio
export function selectStreams(info, preset, login) {
  info = info || {};
  const vids = (info.video || []).slice();
  const auds = (info.audio || []).slice();
  const notes = [];
  // 兼容真实 API 的数组形态（如 dash.dolby.audio）与旧的对象形态；空数组视为无
  const oneAudio = v => (Array.isArray(v)
    ? (v.slice().sort((a, b) => ((b && b.bandwidth) || 0) - ((a && a.bandwidth) || 0))[0] || null)
    : (v || null));
  const flac = oneAudio(info.flac);
  const dolby = oneAudio(info.dolby);

  const bestAudio = () => {
    if (auds.length) {
      const aac = auds.filter(a => hasCodec(a, "mp4a"));
      const a = (aac.length ? aac : auds).slice()
        .sort((x, y) => (y.bandwidth || 0) - (x.bandwidth || 0))[0];
      if (!aac.length && a && !hasCodec(a, "mp4a")) {
        notes.push(`音轨编码为 ${(a && a.codecs) || "未知"}，部分播放器可能不支持`);
      }
      return a;
    }
    if (flac) {
      notes.push("该视频使用 FLAC 音轨，部分播放器可能不支持");
      return flac;
    }
    if (dolby) {
      notes.push("该视频仅提供杜比音轨（dolby.audio），部分播放器可能不支持");
      return dolby;
    }
    return null;
  };

  if (preset === "audio") {
    const a = bestAudio();
    if (a) return { audio: a, video: null, label: "仅音频", notes: ["只下载音频轨", ...notes] };
    if (!auds.length && !flac && !dolby && (info.durl || []).length) {
      // 仅合并直链：交由调用方给出“不支持仅音频”的明确提示，而不是保存成音频
      return { video: null, audio: null, single: info.durl[0], label: "直链",
               notes: ["该视频仅提供合并直链（非 DASH），不支持仅音频保存"] };
    }
    return { audio: null, video: null, label: "", notes: ["该视频没有音频轨"] };
  }
  // 非 DASH（无 video/audio 但给了合并直链 durl）：走直链保存
  if (!vids.length && !auds.length && !flac && !dolby && (info.durl || []).length) {
    return { video: null, audio: null, single: info.durl[0], label: "直链",
             notes: ["该视频仅提供合并直链（非 DASH），按直链保存"] };
  }
  if (!vids.length) {
    const a = bestAudio();
    return a
      ? { video: null, audio: a, label: "仅音频", notes: ["该视频没有可用的视频流", ...notes] }
      : { video: null, audio: null, label: "", notes: ["该视频没有可用的媒体流"] };
  }

  let cand = vids;
  const cap = { "1080p_high": 1080, "1080p": 1080, "720p": 720 }[preset];
  if (cap) cand = vids.filter(f => hOf(f) <= cap);
  if (!cand.length) cand = vids;

  const by = fn => (a, b) => { const d = fn(b) - fn(a); return d || ((b.bandwidth || 0) - (a.bandwidth || 0)); };
  const sorters = {
    auto: by(hOf),
    // 先保证高码率档（1080P+/60/HDR/杜比，且都 ≥1080P）优先，再按高度、码率
    "1080p_high": by(f => (HIGH_BITRATE_QN.has(Number(f.id)) ? 1 : 0) * 10000 + hOf(f)),
    // 分辨率优先，AVC 仅作同分辨率内次级偏好（避免 720P AVC 压过 1080P HEVC）
    "1080p": by(f => hOf(f) * 10 + (hasCodec(f, "avc") ? 1 : 0)),
    "720p": by(hOf),
  };
  const v = cand.slice().sort(sorters[preset] || sorters.auto)[0];

  const h = hOf(v), mbps = Math.round((v.bandwidth || 0) / 1000);
  const label = `${QN_NAME[v.id] || h + "P"}·${mbps}kbps`;
  if (cap && h < cap) {
    notes.push(`无法达到 ${cap}P：最高仅 ${h}P`
      + (login && !login.isLogin ? "（未登录，游客最高 480P）" : "（该视频未提供更高档）"));
  }
  if (preset === "1080p_high" && h === 1080 && !HIGH_BITRATE_QN.has(Number(v.id))) {
    const hasHigh = vids.some(f => hOf(f) === 1080 && HIGH_BITRATE_QN.has(Number(f.id)));
    if (!hasHigh) notes.push("该视频没有 1080P 高码率档，已用 1080P 最高码率");
    else if (login && !login.vip) notes.push("1080P 高码率为大会员专享，当前账号非会员，已回退");
  }
  if (VIP_QN.has(Number(v.id)) && login && !login.isLogin) {
    notes.push("所选为大会员画质，非会员可能被降级");
  }
  if (!notes.length) notes.push(`已选择 ${label}`);
  return { video: v, audio: bestAudio(), label, notes };
}

// 分 P 选择：严格模式；pages 为“全部/空”时若给定 defaultPage 则只选该页（保留 URL ?p=）
export function parsePages(spec, total, defaultPage = 0) {
  const raw = String(spec == null ? "" : spec).trim();
  const low = raw.toLowerCase();
  if (!low) {
    // 留空：带 ?p=N 时只选该页，否则全选（与 Python/轻量插件一致）
    const p = Number(defaultPage || 0);
    if (p >= 1 && p <= total) return [p];
    return Array.from({ length: total }, (_, i) => i + 1);
  }
  if (low === "全部" || low === "all" || low === "*") {
    return Array.from({ length: total }, (_, i) => i + 1);   // 显式“全部”强制全选
  }
  const bad = `分P选择无效：${raw}（该视频共 ${total} P，可填 3 / p3 / 1-5 / 1,3,5）`;
  const out = new Set();
  for (const tokRaw of low.split(/[,，、;；\s]+/)) {
    if (!tokRaw) continue;
    const tok = tokRaw.replace(/^(p|第)/, "").replace(/p$/, "").trim();
    const m = /^(\d+)\s*[-~至到]\s*(\d+)?$/.exec(tok);
    if (m) {
      const a = Number(m[1]), b = m[2] ? Number(m[2]) : total;
      if (a < 1 || a > total || b < 1 || b > total) throw new Error(bad);
      for (let i = Math.min(a, b); i <= Math.max(a, b); i++) out.add(i);
    } else if (/^\d+$/.test(tok)) {
      const n = Number(tok);
      if (n < 1 || n > total) throw new Error(bad);
      out.add(n);
    } else {
      throw new Error(bad);
    }
  }
  if (!out.size) throw new Error(bad);
  return [...out].sort((a, b) => a - b);
}
