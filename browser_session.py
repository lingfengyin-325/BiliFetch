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
import hashlib
import json
import re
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
CHROME_PATHS = [
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
]


def needed_files(profile="Default"):
    """克隆配置所需的最小文件集（仅 Local State 与指定 profile 的 Cookie/Preferences）。"""
    p = (profile or "Default").strip() or "Default"
    return ["Local State", f"{p}/Network/Cookies", f"{p}/Network/Cookies-journal",
            f"{p}/Preferences"]


NEEDED = needed_files("Default")   # 兼容旧引用


def find_browser(name="edge"):
    name = (name or "auto").strip().lower()
    if name in ("edge", "auto"):
        for p in EDGE_PATHS:
            if os.path.exists(p):
                return p
        for exe in ("msedge", "msedge.exe"):
            p = shutil.which(exe)
            if p:
                return p
    if name in ("chrome", "auto"):
        for p in CHROME_PATHS:
            if p and os.path.exists(p):
                return p
        for exe in ("chrome", "chrome.exe"):
            p = shutil.which(exe)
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
        m = re.search(rb"(?im)^sec-websocket-accept:\s*(\S+)\s*$", head)
        expect = base64.b64encode(hashlib.sha1(
            (key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("latin1")).digest()).decode("latin1")
        if not m or m.group(1).decode("latin1").strip() != expect:
            raise IOError("WebSocket 握手校验失败（Sec-WebSocket-Accept 不匹配）")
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
        try:
            self.sock.settimeout(max(1.0, timeout))
        except OSError:
            pass
        self._send(json.dumps({"id": mid, "method": method, "params": params or {}}).encode())
        buf, end = b"", time.time() + timeout
        while True:
            left = end - time.time()
            if left <= 0:
                raise TimeoutError("CDP 调用超时")
            try:
                self.sock.settimeout(max(0.05, left))
                fin, op, data = self._frame()
            except socket.timeout:
                raise TimeoutError("CDP 调用超时")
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
def _wait_devtools(port, timeout=25, proc=None):
    end = time.time() + timeout
    while time.time() < end:
        if proc is not None and proc.poll() is not None:
            raise RuntimeError("浏览器已退出（登录窗口已关闭）")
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


def _get_cookies(port, wait=25, proc=None):
    info = _wait_devtools(port, wait, proc=proc)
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


def clone_profile(src_udd, dest, name="edge", profile="Default"):
    """克隆登录所需的最小文件集（仅 Local State 与指定 profile），避免整盘复制与隐私外溢。"""
    dest = Path(dest)
    if dest.exists():
        shutil.rmtree(dest, ignore_errors=True)
    prof = (profile or "Default").strip() or "Default"
    (dest / prof / "Network").mkdir(parents=True, exist_ok=True)
    copied = []
    for rel in needed_files(prof):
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
    if f"{prof}/Network/Cookies" not in copied:
        raise FileNotFoundError(
            f"未找到 profile「{prof}」的 Cookie 库，请检查 config.json 的 profile 是否填对"
            "（也可能是浏览器未在该配置下登录过 bilibili.com）")
    return dest


def _kill_tree(proc):
    """结束浏览器及其子进程（Windows 用 taskkill /T），避免残留进程占用临时目录。"""
    if proc is None:
        return
    if os.name == "nt":
        try:
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                           capture_output=True, timeout=15,
                           creationflags=0x08000000 if os.name == "nt" else 0)
        except Exception:
            pass
    try:
        proc.terminate()
    except Exception:
        pass
    try:
        proc.wait(timeout=5)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def _rmtree_retry(path, tries=6, delay=0.4):
    for _ in range(tries):
        try:
            shutil.rmtree(path)
            return True
        except FileNotFoundError:
            return True
        except OSError:
            time.sleep(delay)
    return False


def _cleanup_stale_profiles():
    """清理异常退出残留的临时克隆目录：仅限本工具前缀，且超过 6 小时未改动。"""
    import glob
    root = tempfile.gettempdir()
    now = time.time()
    for d in glob.glob(os.path.join(root, "bilifetch-profile-*")):
        try:
            if now - os.path.getmtime(d) > 6 * 3600:
                shutil.rmtree(d, ignore_errors=True)
        except OSError:
            pass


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
        def _ck(v):
            return str(v or "").replace("\t", "").replace("\r", "").replace("\n", "")
        lines.append("\t".join([_ck(dom_f), "FALSE" if host_only else "TRUE",
                                _ck(c.get("path") or "/"), "FALSE", str(exp),
                                _ck(c.get("name") or ""), _ck(c.get("value") or "")]))
    Path(path).write_text("\n".join(lines) + "\n", "utf-8")
    try:                                   # Cookie 含登录凭据：尽量收紧为仅当前用户可读（Windows 依赖目录 ACL）
        os.chmod(path, 0o600)
    except OSError:
        pass
    return path


def capture(cfg, tool_dir, mode="reuse", wait_login=240, log=print):
    """返回 (cookies_txt_path, meta)。mode: reuse | window"""
    browser = (cfg.get("browser") or "edge").lower()
    if browser == "auto":
        browser = "edge"
    if browser not in ("edge", "chrome"):
        raise RuntimeError(
            f"browser={browser} 不支持经 CDP 抓取登录态（仅支持 edge / chrome）；"
            "可改用 edge/chrome，或在 config.json 用 cookies_file 指定 cookies.txt")
    exe = find_browser(browser)
    if not exe:
        raise RuntimeError(f"未找到 {browser} 可执行文件（已尝试默认安装路径与 PATH，"
                           "可在 config.json 的 browser 改为 edge 或 chrome）")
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
        profile = (cfg.get("profile") or "Default").strip() or "Default"
        _cleanup_stale_profiles()
        tmp = Path(tempfile.mkdtemp(prefix="bilifetch-profile-"))
        proc = None
        try:
            log(f"克隆 {browser}（profile: {profile}）登录配置…")
            clone_profile(src, tmp, browser, profile)
            port = free_port()
            proc = _launch(exe, tmp, port, headless=True)
            cks = _get_cookies(port)
        finally:
            _kill_tree(proc)
            _rmtree_retry(tmp)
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
    closed_early = False
    try:
        try:
            _wait_devtools(port, 30, proc=proc)
        except RuntimeError:
            closed_early = True
            raise
        while time.time() < end:
            if proc.poll() is not None:
                closed_early = True
                break
            try:
                cks = _get_cookies(port, wait=5, proc=proc)
            except Exception:
                if proc.poll() is not None:
                    closed_early = True
                    break
                cks = []
            if any(c.get("name") == "SESSDATA" and c.get("value") for c in cks):
                time.sleep(1.5)
                try:
                    cks = _get_cookies(port, wait=5, proc=proc)
                except Exception:
                    pass
                break
            time.sleep(2.0)
    finally:
        _kill_tree(proc)
    if not any(c.get("name") == "SESSDATA" and c.get("value") for c in cks):
        if closed_early:
            raise RuntimeError("登录窗口已关闭，未获取到 B 站登录态")
        raise TimeoutError("等待登录超时，未获取到 B 站登录态")
    to_netscape(cks, cookies_txt)
    meta = {"mode": mode, "count": len([c for c in cks if "bilibili" in (c.get("domain") or "")]),
            "at": time.time()}
    (tool_dir / "session.json").write_text(json.dumps(meta, ensure_ascii=False), "utf-8")
    return str(cookies_txt), meta
