// 分片并发下载：Range 多连接 + 单分片重试 + 进度回调（字节绝对量）
export async function probe(url, signal) {
  const r = await fetch(url, { headers: { Range: "bytes=0-0" }, signal, cache: "no-store" });
  if (r.status === 206) {
    const m = /\/(\d+)\s*$/.exec(r.headers.get("Content-Range") || "");
    if (m) return { size: Number(m[1]), ranged: true };
    return { size: null, ranged: false };
  }
  const len = Number(r.headers.get("Content-Length") || 0);
  return { size: len > 1 ? len : null, ranged: false };
}

async function fetchRange(url, start, end, signal, retries, onPart) {
  let last;
  for (let a = 0; a <= retries; a++) {
    try {
      const r = await fetch(url, {
        headers: { Range: `bytes=${start}-${end}` },
        signal, cache: "no-store",
      });
      if (r.status !== 206) throw new Error(`分片请求返回 HTTP ${r.status}`);
      const reader = r.body.getReader();
      const buf = new Uint8Array(end - start + 1);
      let off = 0;
      for (;;) {
        const { done, value } = await reader.read();
        if (done) break;
        buf.set(value, off);
        off += value.length;
        onPart(off);                       // 覆盖式，不累加，重试不会虚增
      }
      if (off !== buf.length) throw new Error("分片数据不完整");
      return buf;
    } catch (e) {
      if (signal.aborted) throw new DOMException("已取消", "AbortError");
      last = e;
      await new Promise(r => setTimeout(r, 800 * (a + 1)));
    }
  }
  throw last;
}

async function single(url, signal, retries, onBytes) {
  let last;
  for (let a = 0; a <= retries; a++) {
    try {
      const r = await fetch(url, { signal, cache: "no-store" });
      if (!r.ok) throw new Error(`下载失败 HTTP ${r.status}`);
      const reader = r.body.getReader();
      const parts = [];
      let off = 0;
      for (;;) {
        const { done, value } = await reader.read();
        if (done) break;
        parts.push(value);
        off += value.length;
        onBytes(off);
      }
      return off;
    } catch (e) {
      if (signal.aborted) throw new DOMException("已取消", "AbortError");
      last = e;
      await new Promise(r => setTimeout(r, 800 * (a + 1)));
    }
  }
  throw last;
}

export async function download(url, { signal, connections = 6, retries = 3, onProgress, label }) {
  const { size, ranged } = await probe(url, signal);
  if (!size || !ranged) {
    const got = await single(url, signal, retries, n => onProgress?.(n, label));
    return { size: got, chunks: null };
  }
  const per = Math.max(2 << 20, Math.ceil(size / (connections * 6)));
  const n = Math.ceil(size / per);
  const chunks = new Array(n);
  const prog = new Float64Array(n);
  const report = () => {
    let s = 0;
    for (let i = 0; i < n; i++) s += prog[i];
    onProgress?.(s, label);
  };
  let next = 0;
  const worker = async () => {
    for (;;) {
      if (signal.aborted) throw new DOMException("已取消", "AbortError");
      const i = next++;
      if (i >= n) return;
      const start = i * per, end = Math.min(size, start + per) - 1;
      chunks[i] = await fetchRange(url, start, end, signal, retries, off => {
        prog[i] = Math.min(off, end - start + 1);
        report();
      });
    }
  };
  await Promise.all(Array.from({ length: Math.min(connections, n) }, worker));
  return { size, chunks };
}
