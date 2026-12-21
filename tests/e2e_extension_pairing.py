# -*- coding: utf-8 -*-
"""可重复执行的真实浏览器 E2E：轻量插件配对（伪造服务拒绝 / 令牌模式 / 真实服务）。

运行前提：Windows + Edge；真实服务阶段需先启动本地 BiliFetch（默认 127.0.0.1:8765）且联网。
用法：python tests/e2e_extension_pairing.py
"""
import hashlib
import json
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import bilidl  # noqa: E402
import browser_session as bs  # noqa: E402

EXT = str((ROOT / "extension").resolve())
results = []


def check(name, cond, extra=""):
    results.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + (f"  [{str(extra)[:220]}]" if extra and not cond else ""))


class _NoSession:
    def __init__(self):
        self.info = {"ok": True, "checked": True, "uname": "e2e", "vip": False, "level": 5,
                     "msg": "已登录", "source": "e2e", "expire": 0}
        self.err = ""


# ---------- 1) 伪造服务：自称 app=BiliFetch 但拿不出正确 HMAC ----------
fake_log = []


class FakeH(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _rec(self):
        fake_log.append((self.command, self.path.split("?")[0],
                         self.headers.get("X-BF-Token"), bool(self.headers.get("Cookie"))))

    def do_GET(self):
        self._rec()
        if self.path.startswith("/api/ping"):
            b = json.dumps({"ok": True, "app": "BiliFetch", "auth_required": False}).encode()
        elif self.path.startswith("/api/pair"):
            b = json.dumps({"app": "BiliFetch", "v": 1, "mac": "00" * 32}).encode()
        else:
            b = b"{}"
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_POST(self):
        self._rec()
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"{}")


fake = ThreadingHTTPServer(("127.0.0.1", 0), FakeH)
FPORT = fake.server_address[1]
threading.Thread(target=fake.serve_forever, daemon=True).start()

# ---------- 2) 进程内令牌模式服务：验证扩展后台在真实 Chromium 下带 X-BF-Token 访问 ----------
TOK = "e2e-token-mode-0123456789"
cfg_tmp = Path(tempfile.mkdtemp(prefix="pair-tok-"))
old_cfg_path = bilidl.CONFIG_PATH
bilidl.CONFIG_PATH = cfg_tmp / "config.json"
cfg = dict(bilidl.DEFAULTS)
cfg["output_dir"] = str(cfg_tmp / "out")
eng = bilidl.Engine(cfg, _NoSession(), clean=False)
eng.login_ready.set()
bilidl.Handler.engine = eng
bilidl.Handler.require_token = True
bilidl.Handler.auth_token = TOK
bilidl.Handler.pair_secret = TOK
tsrv = bilidl._LocalServer(("127.0.0.1", 0), bilidl.Handler)
TPORT = tsrv.server_address[1]
threading.Thread(target=tsrv.serve_forever, daemon=True).start()

# ---------- 3) 真实服务地址与配对码（从本机 config.json 读取） ----------
real_cfg = json.loads((ROOT / "config.json").read_text("utf-8")) if (ROOT / "config.json").exists() else {}
SECRET = str(real_cfg.get("access_token") or real_cfg.get("pair_secret") or "")
REAL_BASE = f"http://127.0.0.1:{int(real_cfg.get('port') or 8765)}"
try:
    with urllib.request.urlopen(REAL_BASE + "/api/ping", timeout=3) as r:
        REAL_UP = json.loads(r.read()).get("app") == "BiliFetch"
except Exception:
    REAL_UP = False

tmp = Path(tempfile.mkdtemp(prefix="pair-e2e-"))
port = bs.free_port()
exe = bs.find_browser("edge")
A = "abcdefghijklmnop"
EID = "".join(A[x >> 4] + A[x & 15] for x in hashlib.sha256(EXT.encode("utf-16-le")).digest()[:16])
proc = subprocess.Popen([exe, f"--user-data-dir={tmp}", f"--remote-debugging-port={port}",
                         f"--load-extension={EXT}", "--no-first-run", "--no-default-browser-check",
                         "--window-size=380,760", "about:blank"],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=0x08000000)


def targets():
    return json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=10).read())


try:
    bs._wait_devtools(port, 30)
    time.sleep(3)
    ver = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=10).read())
    bws = bs.WS(ver["webSocketDebuggerUrl"])
    r = bws.call("Target.createTarget", {"url": f"chrome-extension://{EID}/popup.html"})
    time.sleep(3)
    page = next(t for t in targets() if t["id"] == r["targetId"])
    ws = bs.WS(page["webSocketDebuggerUrl"])
    ws.call("Runtime.enable")

    def js(expr, t=60):
        ws.sock.settimeout(t + 8)
        rr = ws.call("Runtime.evaluate", {"expression": expr, "awaitPromise": True,
                                         "returnByValue": True}, timeout=t)
        if "exceptionDetails" in rr:
            return "EXC " + str(rr["exceptionDetails"].get("exception", {}).get("description"))[:200]
        return rr.get("result", {}).get("value")

    check("全新安装显示未配对", js("document.getElementById('svctxt').textContent") == "未配对")

    # A0) R4-H1：R4 报告攻击路径——伪造 IPv4 页面把自选 ?token= 放 URL，不能自动配对（最多预填，必须用户点击）
    auto = js("""(async () => {
      const orig = chrome.tabs.query;
      let patched = false;
      try {
        chrome.tabs.query = async () => [{ id: 1, url: 'http://127.0.0.1:__FP__/?token=attackerchosen123456' }];
        patched = (await chrome.tabs.query({active: true, currentWindow: true}))[0].url.includes('attackerchosen');
      } catch (e) { patched = false; }
      if (!patched) return JSON.stringify({ patched: false });
      await detectTab();
      const st = await new Promise(r => chrome.storage.local.get(['bf_api', 'bf_pair', 'bf_token'], r));
      const out = {
        patched: true,
        api: document.getElementById('api').value,
        token: document.getElementById('token').value,
        hint: document.getElementById('hint').textContent,
        paired: !!st.bf_pair || !!st.bf_api,
      };
      chrome.tabs.query = orig;
      return JSON.stringify(out);
    })()""".replace("__FP__", str(FPORT)), 30)
    auto_j = json.loads(auto) if auto and auto.startswith("{") else {}
    if auto_j.get("patched"):
        check("恶意页面 URL token 只预填不自动配对", auto_j.get("paired") is False
              and auto_j.get("api") == f"http://127.0.0.1:{FPORT}"
              and auto_j.get("token") == "attackerchosen123456"
              and "确认" in (auto_j.get("hint") or ""), auto)
    else:
        check("恶意页面 URL token 只预填不自动配对（测试桩未能替换 tabs.query）", False, auto)
    time.sleep(0.5)
    check("自动配对路径未向伪造服务发出 pair 请求", not any(x[1] == "/api/pair" for x in fake_log), fake_log)
    unpaired_sess = js("(async()=>{const r=await send('session');return JSON.stringify(r);})()", 30)
    check("自动配对负向：仍拒绝同步登录态", '"ok":false' in unpaired_sess and "配对" in unpaired_sess, unpaired_sess[:160])
    check("自动配对负向：伪造服务未收到 session/import", not any(x[1] == "/api/session/import" for x in fake_log), fake_log)

    # A) 伪造服务配对失败（显式点击但配对码不对），且不会收到任何 Cookie / 令牌 / 敏感接口请求
    js(f"document.getElementById('api').value='http://127.0.0.1:{FPORT}';"
       "document.getElementById('token').value='wrongpaircode123456';"
       "document.getElementById('btnPair').click();")
    time.sleep(2)
    hint = js("document.getElementById('hint').textContent")
    check("伪造服务配对失败", "配对失败" in hint and js("document.getElementById('svctxt').textContent") == "配对失败", hint)
    sess = js("(async()=>{const r=await send('session');return JSON.stringify(r);})()", 30)
    check("校验失败时拒绝同步登录态", '"ok":false' in sess and "配对" in sess, sess[:160])
    time.sleep(0.5)
    paths = [x[1] for x in fake_log]
    check("伪造服务未收到敏感接口请求", not any(p in ("/api/session/import", "/api/state", "/api/tasks") for p in paths), paths)
    check("伪造服务未收到 X-BF-Token/Cookie", all(not x[2] and not x[3] for x in fake_log), fake_log)

    # B) 令牌模式：真实 Chromium 扩展后台带 X-BF-Token 访问进程内令牌服务（无预检阻断）
    js(f"document.getElementById('api').value='http://127.0.0.1:{TPORT}';"
       f"document.getElementById('token').value={json.dumps(TOK)};"
       "document.getElementById('btnPair').click();")
    time.sleep(4)
    hint = js("document.getElementById('hint').textContent")
    svc = js("document.getElementById('svctxt').textContent")
    check("令牌模式配对成功（令牌即配对码）", "配对成功" in hint and "令牌模式" in hint and svc == "服务在线", (hint, svc))
    href = js("document.getElementById('openConsole').href")
    check("R4-M5：令牌模式控制台链接带 ?token=", f"?token={TOK}" in (href or ""), href)
    st = js("(async()=>{const r=await send('state');return JSON.stringify(r);})()", 30)
    check("Chromium 扩展后台带 X-BF-Token 访问令牌接口成功", '"ok":true' in st, st[:200])

    # B2) H-2 / H-3 / M-9：在真实浏览器中打开令牌模式控制台，验证前端脚本行为
    console_url = f"http://127.0.0.1:{TPORT}/?token={TOK}"
    rc = bws.call("Target.createTarget", {"url": console_url})
    time.sleep(2.5)
    cpage = next(t for t in targets() if t["id"] == rc["targetId"])
    cws = bs.WS(cpage["webSocketDebuggerUrl"])
    cws.call("Runtime.enable")

    def cjs(expr, t=30):
        cws.sock.settimeout(t + 8)
        rr = cws.call("Runtime.evaluate", {"expression": expr, "awaitPromise": True,
                                          "returnByValue": True}, timeout=t)
        if "exceptionDetails" in rr:
            return "EXC " + str(rr["exceptionDetails"].get("exception", {}).get("description"))[:200]
        return rr.get("result", {}).get("value")

    # 通过页面封装的 api() 调用（会按 H-2 修复逻辑附加 X-BF-Token 请求头）
    fe = cjs("(async()=>{try{const d=await api('/api/state');return JSON.stringify({ok:!!d,loginOk:!!(d.login&&d.login.ok)});}"
             "catch(e){return 'ERR '+e.message;}})()")
    check("H-2：令牌模式控制台页面 JS 带 X-BF-Token 调 API 成功", '"ok":true' in (fe or ""), fe)
    foot = cjs("document.getElementById('foot').textContent || ''")
    check("H-2：控制台页脚显示轻量插件配对码", "轻量插件配对码" in (foot or "") and TOK in (foot or ""), (foot or "")[:200])
    chosen = str(Path.home())
    cjs(f"fsPath={json.dumps(chosen)}; fsChoose(); 'ok'")
    time.sleep(1.3)
    val = cjs("document.getElementById('outdir').value")
    check("H-3：目录浏览器选择后 700ms 轮询不覆盖输入框", val == chosen, val)
    m9 = cjs("(()=>{probed={x:1};probedInput='old';pList=[{index:1}];pSel=new Set([1]);selFormat='80';"
             "document.getElementById('probe').style.display='block';const i=document.getElementById('input');"
             "i.value='newlink';i.dispatchEvent(new Event('input'));"
             "return JSON.stringify({probed:probed,sel:[...pSel],fmt:selFormat,show:document.getElementById('probe').style.display});})()")
    m9j = json.loads(m9) if m9 and m9.startswith("{") else {}
    check("M-9：修改输入框后旧解析/分P/格式被清空", m9j.get("probed") is None and m9j.get("sel") == []
          and m9j.get("fmt") == "" and m9j.get("show") == "none", m9)
    cws.close()

    # C) 真实服务配对与解析
    if REAL_UP and SECRET:
        js(f"document.getElementById('api').value={json.dumps(REAL_BASE)};"
           f"document.getElementById('token').value={json.dumps(SECRET)};"
           "document.getElementById('btnPair').click();")
        time.sleep(4)
        hint = js("document.getElementById('hint').textContent")
        svc = js("document.getElementById('svctxt').textContent")
        check("真实服务配对成功并在线", "配对成功" in hint and svc == "服务在线", (hint, svc))
        pr = js("(async()=>{const r=await send('probe',{url:'https://www.bilibili.com/video/BV1fEyNz6ED5',preset:'720p'});"
                "return JSON.stringify(r);})()", 60)
        ok = False
        if '"ok":true' in pr:
            d = json.loads(pr)["data"]
            opt = next((o for o in d.get("options", []) if str(o.get("format_id")) == str(d.get("default_format"))), None)
            ok = d.get("preset") == "720p" and opt is not None and opt.get("height", 9999) <= 720
            check("配对后经真实服务解析（preset=720p 默认档 ≤720P）", ok, (d.get("preset"), opt))
        if not ok:
            check("配对后经真实服务解析（preset=720p 默认档 ≤720P）", False, pr[:220])
        saved = json.loads((ROOT / "config.json").read_text("utf-8"))
        check("服务端登记已配对扩展 ID", EID in (saved.get("paired_extensions") or []), saved.get("paired_extensions"))
    else:
        print("SKIP 真实服务配对与解析（未检测到运行中的本地服务或配对码；请先启动 start.bat）")
    ws.close()
    bws.close()
finally:
    proc.terminate()
    try:
        proc.wait(timeout=8)
    except Exception:
        proc.kill()
    fake.shutdown()
    tsrv.shutdown()
    tsrv.server_close()
    bilidl.CONFIG_PATH = old_cfg_path

bad = [n for n, ok in results if not ok]
print(f"\n共 {len(results)} 项，失败 {len(bad)} 项")
raise SystemExit(1 if bad else 0)
