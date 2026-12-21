// 独立插件 fMP4 合并器回归测试（合成 DASH：视频 90kHz / 音频 48kHz 各 3 个分片）
// 运行：node tests/test_mux.mjs   （或 npm run test:ext）
import assert from "node:assert/strict";
import { mux } from "../extension-standalone/lib/mux.js";

const te = new TextEncoder();
const u32 = n => [(n >>> 24) & 255, (n >>> 16) & 255, (n >>> 8) & 255, n & 255];
const cat = (...arrs) => {
  const len = arrs.reduce((n, a) => n + a.length, 0);
  const o = new Uint8Array(len);
  let p = 0;
  for (const a of arrs) { o.set(a, p); p += a.length; }
  return o;
};
const box = (type, ...payload) => {
  const body = cat(...payload);
  return cat(new Uint8Array([...u32(8 + body.length), ...te.encode(type)]), body);
};
const full = (type, version, flags, ...payload) =>
  box(type, new Uint8Array([version, (flags >> 16) & 255, (flags >> 8) & 255, flags & 255]), ...payload);
const zeros = n => new Uint8Array(n);

function mvhd(nextTrack) {
  const p = cat(zeros(8), zeros(8), zeros(76));
  const a = new Uint8Array(p.length + 4);
  a.set(p);
  a.set(new Uint8Array(u32(nextTrack)), p.length);
  return full("mvhd", 0, 0, a);
}
function tkhd(trackID, v = 0) {
  const body = v
    ? cat(zeros(8), zeros(8), new Uint8Array(u32(trackID)), zeros(60))
    : cat(zeros(4), zeros(4), new Uint8Array(u32(trackID)), zeros(60));
  return full("tkhd", v, 0, body);
}
function mdhd(ts, v = 0) {
  const body = v
    ? cat(zeros(8), zeros(8), new Uint8Array(u32(ts)), zeros(4))
    : cat(zeros(4), zeros(4), new Uint8Array(u32(ts)), zeros(8));
  return full("mdhd", v, 0, body);
}
const trak = (trackID, ts) => box("trak", tkhd(trackID), box("mdia", mdhd(ts)));
const trex = trackID => full("trex", 0, 0, new Uint8Array(u32(trackID)),
  new Uint8Array(u32(1)), new Uint8Array(u32(1024)), zeros(8));
const moof = (seq, trackID, time) => box("moof",
  full("mfhd", 0, 0, new Uint8Array(u32(seq))),
  box("traf",
    full("tfhd", 0, 0x20000, new Uint8Array(u32(trackID))),
    full("tfdt", 0, 0, new Uint8Array(u32(time)))));
const mdat = (n = 16) => box("mdat", new Uint8Array(n).fill(0x5a));
const ftyp = () => box("ftyp", te.encode("iso5"), new Uint8Array(u32(512)), te.encode("iso6dash"));

const V_TS = 90000, A_TS = 48000;
// 音频错开 0.5s 起步，用来检验按解码时间交错（而不是先全部视频再全部音频）
const vFrags = [0, 1, 2].map(i => cat(moof(i + 1, 1, i * V_TS), mdat(40)));
const aFrags = [0, 1, 2].map(i => cat(moof(i + 1, 1, i * A_TS + A_TS / 2), mdat(20)));
const video = cat(ftyp(), box("moov", mvhd(2), trak(1, V_TS), box("mvex", trex(1))), ...vFrags);
const audio = cat(ftyp(), box("moov", mvhd(2), trak(1, A_TS), box("mvex", trex(1))), ...aFrags);

const out = mux(video, audio);

function boxes(b, s, e) {
  const o = [];
  let i = s;
  while (i + 8 <= e) {
    const size = ((b[i] << 24) | (b[i + 1] << 16) | (b[i + 2] << 8) | b[i + 3]) >>> 0;
    const type = String.fromCharCode(b[i + 4], b[i + 5], b[i + 6], b[i + 7]);
    o.push({ type, start: i, size, end: i + size });
    i += size;
  }
  return o;
}
const u32r = (b, o) => ((b[o] << 24) | (b[o + 1] << 16) | (b[o + 2] << 8) | b[o + 3]) >>> 0;
const top = boxes(out, 0, out.length);
const moov = top.find(x => x.type === "moov");
assert.ok(moov, "输出缺少 moov");
const mk = boxes(out, moov.start + 8, moov.end);
const mvex = mk.find(x => x.type === "mvex");
const trexIds = boxes(out, mvex.start + 8, mvex.end).filter(x => x.type === "trex")
  .map(x => u32r(out, x.start + 8 + 4));
const tkhdIds = mk.filter(x => x.type === "trak").map(tk => {
  const th = boxes(out, tk.start + 8, tk.end).find(x => x.type === "tkhd");
  return u32r(out, th.start + 8 + 4 + (out[th.start + 8] ? 16 : 8));
});
const mvhdNext = (() => { const b = mk.find(x => x.type === "mvhd"); return u32r(out, b.end - 4); })();
const frags = [];
for (const b of top) {
  if (b.type !== "moof") continue;
  const k = boxes(out, b.start + 8, b.end);
  const mfhd = k.find(x => x.type === "mfhd");
  const traf = k.find(x => x.type === "traf");
  const tk = boxes(out, traf.start + 8, traf.end);
  const tfhd = tk.find(x => x.type === "tfhd");
  const tfdt = tk.find(x => x.type === "tfdt");
  frags.push({
    seq: u32r(out, mfhd.start + 8 + 4),
    track: u32r(out, tfhd.start + 8 + 4),
    time: u32r(out, tfdt.start + 8 + 4),
  });
}

assert.deepEqual(trexIds, [1, 2], "trex.track_ID 应为 1,2");
assert.deepEqual(tkhdIds, [1, 2], "tkhd.track_ID 应为 1,2");
assert.equal(mvhdNext, 3, "mvhd.next_track_ID 应为 3");
assert.deepEqual(frags.map(f => f.seq), [1, 2, 3, 4, 5, 6], "mfhd.sequence_number 应连续重排");
assert.equal(frags.filter(f => f.track === 1).length, 3, "视频分片应保持 track 1");
assert.equal(frags.filter(f => f.track === 2).length, 3, "音频分片应改为 track 2");
const times = frags.map(f => (f.track === 1 ? f.time / V_TS : f.time / A_TS));
for (let i = 1; i < times.length; i++) {
  assert.ok(times[i] >= times[i - 1] - 1e-9, `分片应按时间交错，实际序列 ${times.map(t => t.toFixed(2)).join(",")}`);
}
// L-16：关键 box 缺失/不支持打包时给明确错误而不是 TypeError
{
  assert.throws(() => mux(new Uint8Array(0), audio), /缺少 ftyp|缺少 moov/);
  const noMoovV = cat(ftyp(), ...vFrags);
  assert.throws(() => mux(noMoovV, audio), /视频缺少 moov/);
  // tfdh 含 base-data-offset-present（暂不支持）时明确报错
  const moofBad = (seq, trackID, time) => box("moof",
    full("mfhd", 0, 0, new Uint8Array(u32(seq))),
    box("traf",
      full("tfhd", 0, 0x020001, new Uint8Array(u32(trackID))),
      full("tfdt", 0, 0, new Uint8Array(u32(time)))));
  const badV = cat(ftyp(), box("moov", mvhd(2), trak(1, V_TS), box("mvex", trex(1))),
    cat(moofBad(1, 1, 0), mdat(10)));
  assert.throws(() => mux(badV, audio), /base-data-offset-present/);
}
console.log("test_mux: all assertions passed");
