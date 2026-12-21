// 把 B 站 DASH 的视频/音频 fMP4 拼成单文件（只搬 box，不重编码）
const T = new TextDecoder("latin1");
const u32 = (b, o) => ((b[o] << 24) | (b[o + 1] << 16) | (b[o + 2] << 8) | b[o + 3]) >>> 0;
const w32 = (b, o, v) => { v >>>= 0; b[o] = v >>> 24; b[o + 1] = v >>> 16; b[o + 2] = v >>> 8; b[o + 3] = v; };
const u64 = (b, o) => u32(b, o) * 4294967296 + u32(b, o + 4);
const NAME = new TextEncoder();

function boxes(b, start, end) {
  const out = [];
  let i = start;
  while (i + 8 <= end) {
    let size = u32(b, i), hdr = 8;
    const type = T.decode(b.subarray(i + 4, i + 8));
    if (size === 1) { size = u64(b, i + 8); hdr = 16; }
    else if (size === 0) size = end - i;
    if (size < 8 || i + size > end) break;
    out.push({ type, start: i, size, hdr, end: i + size });
    i += size;
  }
  return out;
}
const pick = (l, t) => l.find(x => x.type === t);
const cut = (src, box) => src.slice(box.start, box.end);

function setSize(buf, base, hdr, size) {
  if (hdr === 16) { w32(buf, base, 1); w32(buf, base + 8, Math.floor(size / 4294967296)); w32(buf, base + 12, size >>> 0); }
  else w32(buf, base, size);
}

// FullBox 字段定位：box 头(hdr) + version/flags(4) + 负载内偏移 off
const fullOffset = (box, off) => box.start + box.hdr + 4 + off;

function timescaleOf(buf, moov) {
  const trak = pick(boxes(buf, moov.start + moov.hdr, moov.end), "trak");
  const mdia = trak && pick(boxes(buf, trak.start + trak.hdr, trak.end), "mdia");
  const mdhd = mdia && pick(boxes(buf, mdia.start + mdia.hdr, mdia.end), "mdhd");
  if (!mdhd) return 1000;
  const v = buf[mdhd.start + 8];                 // version 字节
  const timescale = u32(buf, fullOffset(mdhd, v ? 16 : 8));   // v1: creation(8)+mod(8)，v0: 各 4
  return timescale || 1000;
}

function decodeTime(buf, moof, ts) {
  const traf = pick(boxes(buf, moof.start + moof.hdr, moof.end), "traf");
  const tfdt = traf && pick(boxes(buf, traf.start + traf.hdr, traf.end), "tfdt");
  if (!tfdt) return 0;
  const v = buf[tfdt.start + 8];
  const t = v ? u64(buf, fullOffset(tfdt, 0)) : u32(buf, fullOffset(tfdt, 0));
  return t / ts;
}

export function mux(video, audio) {
  const vb = boxes(video, 0, video.length);
  const ab = boxes(audio, 0, audio.length);
  const ftyp = pick(vb, "ftyp"), vmoov = pick(vb, "moov"), amoov = pick(ab, "moov");
  if (!ftyp) throw new Error("合并失败：视频缺少 ftyp");
  if (!vmoov) throw new Error("合并失败：视频缺少 moov");
  if (!amoov) throw new Error("合并失败：音频缺少 moov");

  const vkids = boxes(video, vmoov.start + vmoov.hdr, vmoov.end);
  const akids = boxes(audio, amoov.start + amoov.hdr, amoov.end);
  const aTrak = pick(akids, "trak"), aMvex = pick(akids, "mvex");
  if (!aTrak) throw new Error("合并失败：音频缺少 trak");
  if (!pick(vkids, "trak")) throw new Error("合并失败：视频缺少 trak");
  const aTrex = aMvex && pick(boxes(audio, aMvex.start + aMvex.hdr, aMvex.end), "trex");

  // 音频轨编号改为 2：tkhd.track_ID (v0 偏移 8 / v1 偏移 16，相对 FullBox 负载)
  const trak = cut(audio, aTrak);
  const trakHdr = boxes(trak, 0, trak.length)[0]?.hdr || 8;
  const tkhd = pick(boxes(trak, trakHdr, trak.length), "tkhd");
  if (tkhd) {
    const v = trak[tkhd.start + 8];
    w32(trak, fullOffset(tkhd, v ? 16 : 8), 2);
  }
  // trex.track_ID 位于 FullBox 负载偏移 0（box 起始 +12）
  let trex = null;
  if (aTrex) { trex = cut(audio, aTrex); w32(trex, 8 + 4, 2); }

  // 重建 moov：视频 trak 原样，音频 trak 插在 mvex 前（无 mvex 则追加），mvex 补音频 trex
  const parts = [];
  let moovLen = vmoov.hdr;
  let trakInserted = false;
  for (const kid of vkids) {
    if (kid.type === "mvex") {
      const inner = boxes(video, kid.start + kid.hdr, kid.end).map(k => cut(video, k));
      if (trex) inner.push(trex);
      const len = inner.reduce((n, b) => n + b.length, 0);
      const mvex = new Uint8Array(8 + len);
      setSize(mvex, 0, 8, mvex.length);
      mvex.set(NAME.encode("mvex"), 4);
      let o = 8;
      for (const b of inner) { mvex.set(b, o); o += b.length; }
      parts.push(trak, mvex);
      trakInserted = true;
      moovLen += trak.length + mvex.length;
      continue;
    }
    const bytes = cut(video, kid);
    if (kid.type === "mvhd") w32(bytes, bytes.length - 4, 3);   // next_track_ID = 3
    parts.push(bytes);
    moovLen += bytes.length;
  }
  if (!trakInserted) { parts.push(trak); moovLen += trak.length; }
  const moov = new Uint8Array(moovLen);
  setSize(moov, 0, vmoov.hdr, moovLen);
  moov.set(NAME.encode("moov"), 4);
  let off = vmoov.hdr;
  for (const b of parts) { moov.set(b, off); off += b.length; }

  // 分片按解码时间交错：一个分片 = moof 及其后直到下一个 moof 的全部 box
  const tsV = timescaleOf(video, vmoov), tsA = timescaleOf(audio, amoov);
  const collect = (buf, list, ts, isAudio) => {
    const out = [];
    for (let i = 0; i < list.length; i++) {
      if (list[i].type !== "moof") continue;
      let end = list[i].end;
      for (let j = i + 1; j < list.length && list[j].type !== "moof"; j++) end = list[j].end;
      // 丢弃随片段携带的 sidx（重排/重组后索引会失效），其余 box 原样拼接
      const subs = boxes(buf, list[i].start, end).filter(x => x.type !== "sidx");
      const raw = new Uint8Array(subs.reduce((n, x) => n + x.size, 0));
      let rp = 0;
      for (const x of subs) { raw.set(buf.subarray(x.start, x.end), rp); rp += x.size; }
      const moof = { start: 0, hdr: subs[0].hdr, end: boxes(raw, 0, raw.length)[0].end };
      out.push({ t: decodeTime(raw, moof, ts), raw, isAudio });
    }
    return out;
  };
  const frags = [...collect(video, vb, tsV, false), ...collect(audio, ab, tsA, true)]
    .sort((x, y) => x.t - y.t);

  const out = [cut(video, ftyp), moov];
  let seq = 0;
  for (const f of frags) {
    const b = f.raw;
    const moof = boxes(b, 0, b.length).find(x => x.type === "moof");
    if (moof) {
      const kids = boxes(b, moof.start + moof.hdr, moof.end);
      const mfhd = pick(kids, "mfhd");
      if (mfhd) w32(b, fullOffset(mfhd, 0), ++seq);           // sequence_number
      const trafs = kids.filter(x => x.type === "traf");
      if (trafs.length !== 1) throw new Error("合并失败：分片 traf 数量不受支持（需为 1）");
      const traf = trafs[0];
      const tfhd = pick(boxes(b, traf.start + traf.hdr, traf.end), "tfhd");
      if (!tfhd) throw new Error("合并失败：分片缺少 tfhd");
      const flags = (b[tfhd.start + tfhd.hdr + 1] << 16)
        | (b[tfhd.start + tfhd.hdr + 2] << 8) | b[tfhd.start + tfhd.hdr + 3];
      if (flags & 0x000001) {
        throw new Error("合并失败：tfhd 含 base-data-offset-present，暂不支持该打包方式");
      }
      if (f.isAudio) w32(b, fullOffset(tfhd, 0), 2);        // track_ID = 2
    }
    out.push(b);
  }

  const total = out.reduce((n, c) => n + c.length, 0);
  const merged = new Uint8Array(total);
  let p = 0;
  for (const c of out) { merged.set(c, p); p += c.length; }
  return merged;
}

export function concat(chunks, size) {
  if (chunks.length === 1) return chunks[0];
  const out = new Uint8Array(size);
  let p = 0;
  for (const c of chunks) { out.set(c, p); p += c.length; }
  return out;
}
