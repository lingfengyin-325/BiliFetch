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

function timescaleOf(buf, moov) {
  const mdia = pick(boxes(buf, moov.start + moov.hdr, moov.end), "mdia");
  const mdhd = mdia && pick(boxes(buf, mdia.start + mdia.hdr, mdia.end), "mdhd");
  if (!mdhd) return 1000;
  const v = buf[mdhd.start + 8];
  return u32(buf, mdhd.start + 8 + (v ? 16 : 8)) || 1000;
}

function decodeTime(buf, moof, ts) {
  const traf = pick(boxes(buf, moof.start + moof.hdr, moof.end), "traf");
  const tfdt = traf && pick(boxes(buf, traf.start + traf.hdr, traf.end), "tfdt");
  if (!tfdt) return 0;
  const v = buf[tfdt.start + 8];
  return (v ? u64(buf, tfdt.start + 12) : u32(buf, tfdt.start + 12)) / ts;
}

export function mux(video, audio) {
  const vb = boxes(video, 0, video.length);
  const ab = boxes(audio, 0, audio.length);
  const ftyp = pick(vb, "ftyp"), vmoov = pick(vb, "moov"), amoov = pick(ab, "moov");
  if (!vmoov || !amoov) throw new Error("合并失败：缺少 moov");

  const vkids = boxes(video, vmoov.start + vmoov.hdr, vmoov.end);
  const akids = boxes(audio, amoov.start + amoov.hdr, amoov.end);
  const aTrak = pick(akids, "trak"), aMvex = pick(akids, "mvex");
  const aTrex = aMvex && pick(boxes(audio, aMvex.start + aMvex.hdr, aMvex.end), "trex");

  // 音频轨编号改为 2
  const trak = cut(audio, aTrak);
  const tkhd = boxes(trak, 0, trak.length).find(x => x.type === "tkhd");
  if (tkhd) w32(trak, tkhd.start + 8 + (trak[tkhd.start + 8] ? 20 : 12), 2);
  let trex = null;
  if (aTrex) { trex = cut(audio, aTrex); w32(trex, 8, 2); }

  // 重建 moov：视频 trak 原样，音频 trak 插在 mvex 前，mvex 补音频 trex
  const parts = [];
  let moovLen = vmoov.hdr;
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
      moovLen += trak.length + mvex.length;
      continue;
    }
    const bytes = cut(video, kid);
    if (kid.type === "mvhd") w32(bytes, bytes.length - 4, 3);
    parts.push(bytes);
    moovLen += bytes.length;
  }
  const moov = new Uint8Array(moovLen);
  setSize(moov, 0, vmoov.hdr, moovLen);
  moov.set(NAME.encode("moov"), 4);
  let off = vmoov.hdr;
  for (const b of parts) { moov.set(b, off); off += b.length; }

  // 分片按解码时间交错，音频分片改 track_id / 重排 mfhd
  const tsV = timescaleOf(video, vmoov), tsA = timescaleOf(audio, amoov);
  const collect = (buf, list, ts, isAudio) => {
    const out = [];
    for (let i = 0; i < list.length; i++) {
      if (list[i].type !== "moof") continue;
      const nxt = list[i + 1];
      const end = nxt && nxt.type === "mdat" ? nxt.end : list[i].end;
      const raw = buf.slice(list[i].start, end);
      const moof = { start: 0, hdr: list[i].hdr, end: raw.length };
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
      if (mfhd) w32(b, mfhd.start + mfhd.hdr, ++seq);
      if (f.isAudio) {
        const traf = pick(kids, "traf");
        const tfhd = traf && pick(boxes(b, traf.start + traf.hdr, traf.end), "tfhd");
        if (tfhd) w32(b, tfhd.start + tfhd.hdr, 2);
      }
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
