#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
浏览器会话抓取：不破解加密，而是让 Edge 自己把 Cookie 交出来（CDP）。

原因：Edge/Chrome 127+ 对 Cookie 启用应用绑定加密（v20），第三方无法解密；
且浏览器运行时会独占锁定 Cookie 库。因此走 DevTools 协议读取。

两条取用方式：
  reuse  —— 浏览器已完全退出时，克隆最小配置集到临时目录，启动无头 Edge 读取
            （复用现有登录，无需重新登录）
  window —— 用工具专属配置目录弹出登录窗口，扫码登录一次后长期复用
"""
import base64
import json
import os
import shutil
import socket
import struct
import subprocess
import tempfile
import time
import urllib.parse
import urllib.request
from pathlib import Path

EDGE_PATHS = [
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
]
# 克隆配置只需这几个文件即可保留登录态
NEEDED = ["Local State", "Default/Network/Cookies", "Default/Network/Cookies-journal",
          "Default/Preferences"]


def find_browser(name="edge"):
    if name in ("edge", "auto"):
        for p in EDGE_PATHS:
            if os.path.exists(p):
                return p
        p = shutil.which("msedge")
        if p:
            return p
    return None


def user_data_dir(name="edge"):
    if name == "edge":
        return Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft/Edge/User Data"
    return Path(os.environ.get("LOCALAPPDATA", "")) / "Google/Chrome/User Data"


def browser_running(name="edge"):
    exe = "msedge.exe" if name == "edge" else "chrome.exe"
    try:
        out = subprocess.run(["tasklist", "/FI", f"IMAGENAME eq {exe}", "/NH"],
                             capture_output=True, text=True, timeout=15,
                             creationflags=0x08000000 if os.name == "nt" else 0)
        return exe.lower() in (out.stdout or "").lower()
    except Exception:
        return False


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


# ------------------------------------------------------------ 极简 WS 客户端
class WS:
    def __init__(self, url, timeout=20):
        u = urllib.parse.urlparse(url)
        host, port = u.hostname, u.port or 80
        path = u.path + (("?" + u.query) if u.query else "")
        self.sock = socket.create_connection((host, port), timeout=timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        req = (f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\n"
               "Upgrade: websocket\r\nConnection: Upgrade\r\n"
               f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n")
        self.sock.sendall(req.encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise IOError("WebSocket 握手失败")
            buf += chunk
        head, self.buf = buf.split(b"\r\n\r\n", 1)
        if b" 101 " not in head.split(b"\r\n")[0] + b" ":
            raise IOError("WebSocket 握手被拒绝：" + head.split(b"\r\n")[0].decode("latin1"))
        self._id = 0

    def _send(self, data, opcode=1):
        mask = os.urandom(4)
        n = len(data)
        head = bytearray([0x80 | opcode])
        if n < 126:
            head.append(0x80 | n)
        elif n < 65536:
            head.append(0x80 | 126)
            head += struct.pack(">H", n)
        else:
            head.append(0x80 | 127)
            head += struct.pack(">Q", n)
        head += mask
        body = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        self.sock.sendall(bytes(head) + body)

    def _read(self, n):
        while len(self.buf) < n:
            chunk = self.sock.recv(1 << 16)
            if not chunk:
                raise IOError("WebSocket 已关闭")
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def _frame(self):
        b0, b1 = self._read(2)
        fin, op, ln = b0 & 0x80, b0 & 0x0F, b1 & 0x7F
        if ln == 126:
            ln = struct.unpack(">H", self._read(2))[0]
        elif ln == 127:
            ln = struct.unpack(">Q", self._read(8))[0]
        return fin, op, self._read(ln)

    def call(self, method, params=None, timeout=25):
        self._id += 1
        mid = self._id
        self._send(json.dumps({"id": mid, "method": method, "params": params or {}}).encode())
        buf, end = b"", time.time() + timeout
        while time.time() < end:
            fin, op, data = self._frame()
            if op == 8:
                raise IOError("WebSocket 被对端关闭")
            if op == 9:
                self._send(data, opcode=10)
                continue
            if op in (0, 1, 2):
                buf += data
            if fin and op in (0, 1, 2) and buf:
                try:
                    msg = json.loads(buf.decode("utf-8"))
                except Exception:
                    buf = b""
                    continue
                buf = b""
                if msg.get("id") == mid:
                    if "error" in msg:
                        raise IOError(f"CDP 错误：{msg['error']}")
                    return msg.get("result") or {}
        raise TimeoutError("CDP 调用超时")

    def close(self):
        try:
            self.sock.close()
        except Exception:
            pass


# --------------------------------------------------------------- 启动与抓取
def _wait_devtools(port, timeout=25):
    end = time.time() + timeout
    while time.time() < end:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=2) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception:
            time.sleep(0.35)
    raise TimeoutError("浏览器调试端口未就绪（可能被安全软件拦截）")


def _launch(exe, udd, port, url="about:blank", headless=True):
    args = [exe, f"--user-data-dir={udd}", f"--remote-debugging-port={port}",
            "--no-first-run", "--no-default-browser-check", "--disable-sync",
            "--disable-background-networking", "--window-size=1080,760"]
    if headless:
        args.append("--headless=new")
    args.append(url)
    return subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            creationflags=0x08000000 if os.name == "nt" else 0)


def _get_cookies(port):
    info = _wait_devtools(port)
    ws = WS(info["webSocketDebuggerUrl"])
    try:
        for method in ("Network.getAllCookies", "Storage.getCookies"):
            try:
                res = ws.call(method, {})
                cks = res.get("cookies") or []
                if cks:
                    return cks
            except Exception:
                continue
        return []
    finally:
        ws.close()


def clone_profile(src_udd, dest, name="edge"):
    """克隆登录所需的最小文件集，避免整盘复制与隐私外溢。"""
    dest = Path(dest)
    if dest.exists():
        shutil.rmtree(dest, ignore_errors=True)
    (dest / "Default/Network").mkdir(parents=True, exist_ok=True)
    copied = []
    for rel in NEEDED:
        s = Path(src_udd) / rel
        if not s.exists():
            continue
        d = dest / rel
        d.parent.mkdir(parents=True, exist_ok=True)
        try:
            shutil.copy2(s, d)
            copied.append(rel)
        except PermissionError:
            raise PermissionError(
                f"{name} 正在运行，Cookie 库被独占锁定，无法读取。"
                f"请先完全退出 {name}（含后台进程），或改用“独立登录窗口”模式。")
    if "Default/Network/Cookies" not in copied:
        raise FileNotFoundError("未找到 Cookie 库，浏览器可能未登录过任何站点")
    return dest


def to_netscape(cookies, path):
    lines = ["# Netscape HTTP Cookie File", "# captured by BiliFetch", ""]
    for c in cookies:
        dom = c.get("domain") or ""
        if "bilibili" not in dom:
            continue
        host_only = bool(c.get("hostOnly"))
        dom_f = dom if host_only or dom.startswith(".") else "." + dom
        exp = int(c.get("expires") or 0)
        if exp <= 0:
            exp = int(time.time()) + 86400
        lines.append("\t".join([dom_f, "FALSE" if host_only else "TRUE",
                                c.get("path") or "/", "FALSE", str(exp),
                                c.get("name") or "", c.get("value") or ""]))
    Path(path).write_text("\n".join(lines) + "\n", "utf-8")
    return path


def capture(cfg, tool_dir, mode="reuse", wait_login=240, log=print):
    """返回 (cookies_txt_path, meta)。mode: reuse | window"""
    browser = (cfg.get("browser") or "edge").lower()
    if browser not in ("edge", "chrome"):
        browser = "edge"
    exe = find_browser(browser)
    if not exe:
        raise RuntimeError(f"未找到 {browser} 可执行文件")
    tool_dir = Path(tool_dir)
    cookies_txt = tool_dir / "cookies.txt"

    if mode == "reuse":
        src = user_data_dir(browser)
        if not src.exists():
            raise FileNotFoundError(f"未找到 {browser} 用户数据目录：{src}")
        if browser_running(browser):
            raise RuntimeError(
                f"{browser} 正在运行，Cookie 库被独占锁定（这是浏览器的安全设计）。"
                "请完全退出后重试，或改用“独立登录窗口”。")
        tmp = Path(tempfile.mkdtemp(prefix="bilifetch-profile-"))
        log(f"克隆 {browser} 登录配置…")
        clone_profile(src, tmp, browser)
        port = free_port()
        proc = _launch(exe, tmp, port, headless=True)
        try:
            cks = _get_cookies(port)
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=6)
            except Exception:
                proc.kill()
            shutil.rmtree(tmp, ignore_errors=True)
        if not any(c.get("name") == "SESSDATA" and c.get("value") for c in cks):
            raise RuntimeError("克隆的配置里没有有效的 B 站登录态，请确认已在浏览器登录过 bilibili.com")
        to_netscape(cks, cookies_txt)
        meta = {"mode": mode, "count": len([c for c in cks if "bilibili" in (c.get("domain") or "")]),
                "at": time.time()}
        (tool_dir / "session.json").write_text(json.dumps(meta, ensure_ascii=False), "utf-8")
        return str(cookies_txt), meta

    # ---- window：工具专属配置目录，扫码登录一次
    udd = tool_dir / ".profile"
    udd.mkdir(parents=True, exist_ok=True)
    port = free_port()
    log("正在打开登录窗口，请用 B 站 App 扫码登录…")
    proc = _launch(exe, udd, port, url="https://passport.bilibili.com/login", headless=False)
    end = time.time() + wait_login
    cks = []
    try:
        _wait_devtools(port, 30)
        while time.time() < end:
            try:
                cks = _get_cookies(port)
            except Exception:
                cks = []
            if any(c.get("name") == "SESSDATA" and c.get("value") for c in cks):
                time.sleep(1.5)
                cks = _get_cookies(port)
                break
            time.sleep(2.0)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=6)
        except Exception:
            proc.kill()
    if not any(c.get("name") == "SESSDATA" and c.get("value") for c in cks):
        raise TimeoutError("等待登录超时，未获取到 B 站登录态")
    to_netscape(cks, cookies_txt)
    meta = {"mode": mode, "count": len([c for c in cks if "bilibili" in (c.get("domain") or "")]),
            "at": time.time()}
    (tool_dir / "session.json").write_text(json.dumps(meta, ensure_ascii=False), "utf-8")
    return str(cookies_txt), meta
