// 输入识别（BV / av / B 站链接 / b23.tv 短链），保留 URL 中的 p 分页参数
const SHORT_HOST_RE = /^(?:b23\.tv|bili2233\.cn)$/i;

export function isShortHost(url) {
  try {
    return SHORT_HOST_RE.test(new URL(url).hostname);
  } catch (e) {
    return false;
  }
}

export function parseKey(raw) {
  let u = String(raw || "").trim();
  if (!u) return null;
  const m = u.match(/https?:\/\/[^\s"'<>，。、）)]+/);
  if (m) u = m[0];
  const pageM = /[?&]p=(\d+)/i.exec(u);
  const page = pageM ? Number(pageM[1]) : 0;
  const withPage = k => { if (k && page >= 1) k.page = page; return k; };
  // BV 号前缀统一大写，其余字符保留大小写（URL 中写成 bv1... 也识别）
  const bv = /bv([0-9A-Za-z]{10})/i.exec(u);
  if (bv) return withPage({ bvid: "BV" + bv[1] });
  const av = /(?:^|\/)av(\d+)/i.exec(u) || /^av(\d+)$/i.exec(u);
  if (av) return withPage({ aid: Number(av[1]) });
  return null;
}

// b23.tv 短链：跟随重定向拿最终地址，必要时读 canonical / og:url；保留页码；带 15s 超时
export async function resolveShort(url, fetchImpl = fetch, timeoutMs = 15000) {
  const ac = new AbortController();
  const timer = setTimeout(() => { try { ac.abort(); } catch (e) { /* ignore */ } }, timeoutMs);
  try {
    const r = await fetchImpl(url, {
      redirect: "follow", credentials: "omit", cache: "no-store", signal: ac.signal,
    });
    const finalUrl = r.url || url;
    let key = parseKey(finalUrl);
    let text = "";
    if (!key) {
      if (typeof r.text === "function") text = await r.text().catch(() => "");
    } else if (r.body && typeof r.body.cancel === "function") {
      try { await r.body.cancel(); } catch (e) { /* ignore */ }
    }
    if (!key && text) {
      const m = /<link[^>]+rel=["']canonical["'][^>]+href=["']([^"']+)["']/i.exec(text)
        || /<meta[^>]+property=["']og:url["'][^>]+content=["']([^"']+)["']/i.exec(text);
      if (m) key = parseKey(m[1]);
    }
    if (key && !key.page) {
      const pg = /[?&]p=(\d+)/i.exec(finalUrl);
      if (pg) key.page = Number(pg[1]);
    }
    return key || null;
  } catch (e) {
    return null;
  } finally {
    clearTimeout(timer);
  }
}

export async function resolveInput(raw, fetchImpl = fetch) {
  const key = parseKey(raw);
  if (key) return key;
  const m = String(raw || "").match(/https?:\/\/[^\s"'<>，。、）)]+/);
  if (m && isShortHost(m[0])) {
    const k = await resolveShort(m[0], fetchImpl);
    if (k && !k.page) {
      const pg = /[?&]p=(\d+)/i.exec(m[0]);
      if (pg) k.page = Number(pg[1]);
    }
    return k;
  }
  return null;
}
