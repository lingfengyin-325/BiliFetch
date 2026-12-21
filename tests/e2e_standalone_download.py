# -*- coding: utf-8 -*-
"""可重复执行的真实浏览器 E2E：独立插件经 b23 短链下载 1080P 并确认保存落盘。

运行前提：Windows + Edge、已联网、仓库根目录有有效 cookies.txt（大会员可到 1080P+ 高码率）。
用法：python tests/e2e_standalone_download.py
"""
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import browser_session as bs  # noqa: E402

EXT = str((ROOT / "extension-standalone").resolve())
BVID = os.environ.get("BF_E2E_BVID", "BV1fEyNz6ED5")
EXPECT_SIZE = int(os.environ.get("BF_E2E_EXPECT_SIZE") or 0)   # 可选：指定期望字节数，默认只做非空/媒体结构校验
POLL_ROUNDS = int(os.environ.get("BF_E2E_POLL_ROUNDS") or 150)
DL = Path(tempfile.mkdtemp(prefix="dl-e2e-"))
tmp = Path(tempfile.mkdtemp(prefix="e2e-standalone-"))
port = bs.free_port()
exe = bs.find_browser("edge")
A = "abcdefghijklmnop"
EID = "".join(A[x >> 4] + A[x & 15] for x in hashlib.sha256(EXT.encode("utf-16-le")).digest()[:16])
results = []


def check(name, cond, extra=""):
    results.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + (f"  [{str(extra)[:200]}]" if extra and not cond else ""))


proc = subprocess.Popen([exe, f"--user-data-dir={tmp}", f"--remote-debugging-port={port}",
                         f"--load-extension={EXT}", "--no-first-run", "--no-default-browser-check",
                         "--window-size=420,760", "about:blank"],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=0x08000000)


def targets():
    return json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=10).read())


try:
    if not (ROOT / "cookies.txt").exists():
        print("需要仓库根目录存在 cookies.txt（B 站登录态）才能运行本 E2E")
        raise SystemExit(2)
    bs._wait_devtools(port, 30)
    time.sleep(3)
    ver = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=10).read())
    bws = bs.WS(ver["webSocketDebuggerUrl"])
    bws.call("Browser.setDownloadBehavior", {"behavior": "allow", "downloadPath": str(DL)})
    cks = []
    for line in open(ROOT / "cookies.txt", encoding="utf-8"):
        if line.startswith("#") or not line.strip():
            continue
        f = line.rstrip("\n").split("\t")
        if len(f) < 7:
            continue
        dom, _, path, _, exp, name, val = f[:7]
        cks.append({"name": name, "value": val, "domain": dom, "path": path,
                    "secure": True, "expires": float(exp), "sameSite": "None"})
    bws.call("Storage.setCookies", {"cookies": cks})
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

    js(f"(async()=>{{await new Promise(s=>chrome.runtime.sendMessage("
       f"{{type:'enqueue',input:'https://www.bilibili.com/video/{BVID}',preset:'auto',pages:'全部'}},s));}})()", 60)
    last, final = "", ""
    for i in range(POLL_ROUNDS):
        time.sleep(2)
        s = js("(async()=>{const d=await chrome.storage.local.get('bf_queue');const q=d.bf_queue||[];"
               "return JSON.stringify(q.map(t=>({s:t.status,p:t.phase,q:t.quality,e:t.error,f:t.file,"
               "sp:t.savedPath,m:t.saveMode,n:t.notes})))})()", 25)
        if s != last:
            print(f"{i*2}s:", s[:200])
            last = s
        if any(k in s for k in ('"done"', '"failed"', '"canceled"')):
            final = s
            break
    check("任务完成", '"done"' in final, final[:260])
    check("保存确认 anchor+id", '"m":"anchor+id"' in final, final[:260])
    files = [(str(f.relative_to(DL)), f.stat().st_size) for f in DL.rglob("*") if f.is_file()]
    size_ok = len(files) == 1 and files[0][1] > 100 * 1024
    if EXPECT_SIZE:
        size_ok = size_ok and files[0][1] == EXPECT_SIZE
    check("文件落盘且非空" + ("（大小匹配期望）" if EXPECT_SIZE else ""), size_ok, files)
    if files:
        ff = __import__("imageio_ffmpeg").get_ffmpeg_exe()
        pr = subprocess.run([ff, "-hide_banner", "-i", str(DL / files[0][0])], capture_output=True, text=True)
        info = "\n".join(l for l in pr.stderr.splitlines() if "Stream #" in l)
        # 只断言存在视频与音频流；清晰度/编码随测试视频与账号会员状态变化，不硬编码
        check("产物含视频流与音频流", "Video:" in info and "Audio:" in info, info[:200])
    ws.close()
    bws.close()
finally:
    proc.terminate()
    try:
        proc.wait(timeout=8)
    except Exception:
        proc.kill()

bad = [n for n, ok in results if not ok]
print(f"\n共 {len(results)} 项，失败 {len(bad)} 项")
raise SystemExit(1 if bad else 0)
