#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
BiliFetch —— 复用浏览器已登录的 B 站会话，按 1080P 高码率优先下载视频。

特性：登录状态检测 / 任务队列 / 失败重试断点续传 / 多线程分片加速 / 极简临时文件。
运行： python bilidl.py            # 启动本地 Web 控制台（默认 127.0.0.1:8765）
       python bilidl.py login      # 命令行检查登录态
       python bilidl.py add BV1xx  # 命令行入队并前台下载
"""
import argparse
import http.cookiejar
import json
import math
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import webbrowser
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "config.json"
WEB_DIR = ROOT / "web"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")
CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0

DEFAULTS = {
    "browser": "edge",              # edge | chrome | firefox | none
    "profile": "Default",           # 浏览器配置文件目录名
    "cookies_file": "",             # 备选：Netscape 格式 cookies.txt（browser=none 时生效）
    "output_dir": "downloads",      # 素材输出目录（相对本工具目录或绝对路径，如 D:/素材）
    "host": "127.0.0.1",
    "port": 8765,
    "workers": 2,                   # 同时下载的任务数
    "connections": 8,               # 单文件分片并发连接数
    "retries": 3,                   # 单个任务失败重试次数
    "quality": "auto",              # auto(最高画质优先) | 1080p_high | 1080p | 720p | audio
    "filename_template": "{uploader}/{date}_{bvid}_{title}[{quality}]",
    "skip_existing": True,          # 目标文件已存在则跳过，避免重复下载
    "keep_parts": False,            # 完成后保留 .part 中间文件（默认清理）
    "max_playlist_items": 50,       # 多 P / 合集最多展开条数
    "auto_open_browser": True,
    "auto_capture": True,           # 启动时自动检测登录态，未登录则自动抓一次
    "auto_capture_wait": 150,       # 自动/手动“独立登录窗口”等待扫码秒数
    "cancel_purge_parts": True,     # 取消任务时立即删除已下载的半成品
}

QN_NAMES = {127: "8K", 126: "杜比视界", 125: "HDR", 120: "4K", 116: "1080P60",
            112: "1080P+高码率", 80: "1080P", 74: "720P60", 64: "720P",
            32: "480P", 16: "360P"}
HIGH_BITRATE_QN = (112, 116, 125, 126)   # 大会员画质档
VIP_QN = {74, 112, 116, 120, 125, 126, 127}   # 需大会员身份的档位


# ---------------------------------------------------------------- 基础工具
def load_config():
    cfg = dict(DEFAULTS)
    if CONFIG_PATH.exists():
        try:
            cfg.update(json.loads(CONFIG_PATH.read_text("utf-8")))
        except Exception:
            pass
    else:
        CONFIG_PATH.write_text(json.dumps(DEFAULTS, ensure_ascii=False, indent=2), "utf-8")
    return cfg


def save_config(cfg):
    """把可持久化的配置写回 config.json（忽略 _ 前缀的运行时字段）。"""
    data = {k: v for k, v in cfg.items() if not str(k).startswith("_")}
    CONFIG_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2), "utf-8")


def human(n):
    if n is None:
        return "-"
    n = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f}{unit}" if unit == "B" else f"{n:.1f}{unit}"
        n /= 1024


def sanitize(name, limit=90):
    name = re.sub(r'[\\/:*?"<>|\r\n\t]+', " ", str(name or "")).strip()
    name = re.sub(r"\s+", " ", name)
    name = name.strip(" .")
    return name[:limit] or "untitled"


def parse_page_selector(spec, total):
    """把分P选择解析为 1 基下标列表。支持 all / 3 / p3 / 第3P / 1-5 / 3- / 1,3,5。"""
    spec = (spec or "all").strip().lower()
    if spec in ("", "all", "*", "全部"):
        return list(range(1, total + 1))
    picked = set()
    for tok in re.split(r"[,，、;；\s]+", spec):
        tok = re.sub(r"^(p|第)\s*", "", tok.strip()).rstrip("p").strip()
        if not tok:
            continue
        m = re.fullmatch(r"(\d+)\s*[-~至到]\s*(\d+)?", tok)
        if m:
            a = int(m.group(1))
            b = int(m.group(2)) if m.group(2) else total
            picked.update(range(min(a, b), max(a, b) + 1))
        elif tok.isdigit():
            picked.add(int(tok))
    return sorted(i for i in picked if 1 <= i <= total)


def normalize_input(text):
    """从分享文案 / 短链 / BV号 / av号 中提取可解析的目标。"""
    text = (text or "").strip()
    if not text:
        raise ValueError("请输入视频链接或 BV 号")
    if re.fullmatch(r"(?i)bv[0-9a-z]{10}", text):
        return "https://www.bilibili.com/video/BV" + text[2:]   # BV 号区分大小写，仅规范前缀
    if re.fullmatch(r"(?i)av\d+", text):
        return "https://www.bilibili.com/video/" + text.lower()
    if re.fullmatch(r"\d{6,}", text):
        return "https://www.bilibili.com/video/av" + text
    m = re.search(r"https?://[^\s\u4e00-\u9fa5\"'<>]+", text)
    if not m:
        raise ValueError("未识别到有效链接或 BV 号")
    url = m.group(0).rstrip("，。、）)]}")
    if "b23.tv" in url or "bili2233" in url:
        req = urllib.request.Request(url, headers={"User-Agent": UA}, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                url = r.geturl()
        except Exception:
            pass
    return url


# ------------------------------------------------------- Cookie / 登录状态
class Session:
    """Cookie 来源优先级：抓取缓存 cookies.txt → 配置的 cookies.txt → 浏览器自动读取。

    缓存文件由 browser_session.capture() 生成（通过 CDP 让浏览器自己交出 Cookie），
    这样既绕开 Cookie 库独占锁，也无需破解应用绑定加密（v20）。
    """

    def __init__(self, cfg, tool_dir=ROOT):
        self.cfg = cfg
        self.tool_dir = Path(tool_dir)
        self.cache = self.tool_dir / "cookies.txt"
        self.jar = None
        self.source = ""
        self.info = {"ok": False, "checked": False, "uname": "", "vip": False,
                     "level": 0, "msg": "尚未检测"}
        self.err = ""
        self.lock = threading.Lock()

    def active_file(self):
        cand = []
        if self.cache.exists() and self.cache.stat().st_size > 40:
            cand.append(self.cache)
        cf = (self.cfg.get("cookies_file") or "").strip()
        if cf and Path(cf).exists():
            cand.append(Path(cf))
        return cand[0] if cand else None

    def _load_file(self, p):
        jar = http.cookiejar.MozillaCookieJar(str(p))
        jar.load(ignore_discard=True, ignore_expires=False)
        return jar

    def _from_browser(self):
        from yt_dlp.cookies import extract_cookies_from_browser

        class _Null:
            def debug(self, m): pass
            def info(self, m): pass
            def warning(self, m): pass
            def error(self, m): pass

        browser = (self.cfg.get("browser") or "none").lower()
        try:
            jar = extract_cookies_from_browser(
                browser, self.cfg.get("profile") or None, logger=_Null())
        except Exception as e:  # noqa: BLE001
            raise RuntimeError(
                f"无法直接读取 {browser} 的 Cookie（{e}）。"
                "浏览器运行时 Cookie 库被独占锁定，且 Edge 127+ 使用应用绑定加密。"
                "请点界面上的“抓取登录态（复用已登录）”，或改用“独立登录窗口”。")
        # 成功则落盘缓存，后续不再触碰浏览器
        try:
            jar.save(str(self.cache), ignore_discard=True, ignore_expires=True)
            os.chmod(self.cache, 0o600)
        except Exception:
            pass
        return jar

    def cookie_header(self, domain="bilibili.com"):
        if self.jar is None:
            return ""
        out = []
        for c in self.jar:
            if domain in (c.domain or ""):
                out.append(f"{c.name}={c.value}")
        return "; ".join(out)

    def refresh(self):
        with self.lock:
            self.err = ""
            self.source = ""
            self.cfg["_cookies_ok"] = False
            f = self.active_file()
            try:
                if f:
                    self.jar = self._load_file(f)
                    self.source = f.name
                elif (self.cfg.get("browser") or "none").lower() not in ("", "none"):
                    self.jar = self._from_browser()
                    self.source = "浏览器直读"
                else:
                    self.jar = http.cookiejar.CookieJar()
                    self.source = "无"
                self.cfg["_cookiefile"] = str(f) if f else (
                    str(self.cache) if self.cache.exists() else "")
                self.cfg["_cookies_ok"] = self.source not in ("", "无")
            except Exception as e:  # noqa: BLE001
                self.jar = http.cookiejar.CookieJar()
                self.err = str(e)
                self.info = {"ok": False, "checked": True, "uname": "", "vip": False,
                             "level": 0, "msg": self.err}
                return self.info
            try:
                hdr = {"User-Agent": UA, "Referer": "https://www.bilibili.com/"}
                ck = self.cookie_header()
                if ck:
                    hdr["Cookie"] = ck
                req = urllib.request.Request(
                    "https://api.bilibili.com/x/web-interface/nav", headers=hdr)
                with urllib.request.urlopen(req, timeout=15) as r:
                    data = json.loads(r.read().decode("utf-8", "replace"))
                d = data.get("data") or {}
                ok = data.get("code") == 0 and bool(d.get("isLogin"))
                exp = 0
                for c in (self.jar or []):
                    if c.name == "SESSDATA" and "bilibili" in (c.domain or ""):
                        exp = int(c.expires or 0)
                self.info = {
                    "ok": ok,
                    "checked": True,
                    "uname": d.get("uname") or "",
                    "vip": d.get("vipStatus") == 1,
                    "level": (d.get("level_info") or {}).get("current_level") or 0,
                    "expire": exp,
                    "msg": "已登录" if ok else (
                        "未登录：请点“抓取登录态”或在浏览器登录 bilibili.com 后刷新"
                        if data.get("code") == 0 else data.get("message") or "登录态无效"),
                    "source": self.source,
                }
            except Exception as e:  # noqa: BLE001
                self.info = {"ok": False, "checked": True, "uname": "", "vip": False,
                             "level": 0, "msg": f"登录检测失败：{e}", "source": self.source}
            return self.info


# ------------------------------------------------------------ 解析与选源
def _h(fmt):
    """清晰度高度：B 站 DASH 的 width/height 有时互换，取短边才是档位高度。"""
    w, h = fmt.get("width"), fmt.get("height")
    if w and h:
        return int(min(w, h))
    return int(h or 0)


def _qn(fmt):
    """B 站清晰度档位（qn）：优先取 quality 字段，其次短边反推。"""
    try:
        q = int(fmt.get("quality"))
        if q in QN_NAMES:
            return q
    except (TypeError, ValueError):
        pass
    return {1080: 80, 720: 64, 480: 32, 360: 16}.get(_h(fmt), 0)


def _label(fmt):
    qn = _qn(fmt)
    h = _h(fmt)
    fps = fmt.get("fps") or 0
    tbr = fmt.get("tbr") or 0
    vc = fmt.get("vcodec") or ""
    codec = ("AVC" if "avc" in vc or "h264" in vc else
             "HEVC" if "hev" in vc or "hvc" in vc else
             "AV1" if "av01" in vc else "?")
    bits = [QN_NAMES.get(qn) or f"{h}P"]
    if fps and fps >= 50:
        bits.append(f"{int(fps)}帧")
    bits.append(f"{int(tbr)}kbps" if tbr else "码率未知")
    bits.append(codec)
    return " · ".join(bits)


def make_ydl_opts(cfg, extra=None):
    class _Null:
        def debug(self, m): pass
        def info(self, m): pass
        def warning(self, m): pass
        def error(self, m): pass

    opts = {"quiet": True, "no_warnings": True, "skip_download": True,
            "noprogress": True, "logger": _Null(), "socket_timeout": 20,
            "extractor_args": {"bilibili": {"prefer_multi_flv": ["false"]}}}
    if not cfg.get("_cookies_ok", True):
        pass  # 会话不可用 → 以游客身份解析，避免反复触发浏览器读取
    elif cfg.get("_cookiefile") and Path(cfg["_cookiefile"]).exists():
        opts["cookiefile"] = cfg["_cookiefile"]
    elif cfg.get("cookies_file") and Path(cfg["cookies_file"]).exists():
        opts["cookiefile"] = cfg["cookies_file"]
    elif (cfg.get("browser") or "none").lower() not in ("", "none"):
        opts["cookiesfrombrowser"] = (cfg["browser"].lower(),
                                      cfg.get("profile") or None, None, None)
    if extra:
        opts.update(extra)
    return opts


def resolve(cfg, url, flat=False):
    """解析视频信息；Cookie 不可用降级为游客解析，偶发风控自动重试。"""
    import yt_dlp

    def _do(c):
        with yt_dlp.YoutubeDL(make_ydl_opts(c, {"extract_flat": flat})) as ydl:
            return ydl.extract_info(url, download=False)

    transient = ("geo-restricted", "bvid", "rate limit", "412", "429", "timed out",
                 "temporarily", "connection")
    last = None
    for attempt in range(3):
        try:
            return _do(cfg)
        except Exception as e:  # noqa: BLE001
            last = e
            msg = str(e).lower()
            if ("cookie" in msg or "failed to load cookies" in msg) and cfg.get("_cookies_ok", True):
                cfg["_cookies_ok"] = False   # 浏览器占锁/加密 → 转游客解析
                continue
            if any(k in msg for k in transient):
                time.sleep(1.5 * (attempt + 1))
                continue
            raise
    raise last


def video_formats(info):
    out = []
    for f in info.get("formats") or []:
        if f.get("vcodec") in (None, "none"):
            continue
        if f.get("ext") in ("m4a", "mp3"):
            continue
        if not f.get("url"):
            continue
        out.append(f)
    out.sort(key=lambda f: ((_h(f)), (f.get("tbr") or 0)), reverse=True)
    return out


def audio_formats(info):
    out = [f for f in (info.get("formats") or [])
           if f.get("acodec") not in (None, "none") and f.get("vcodec") in (None, "none")
           and f.get("url")]
    out.sort(key=lambda f: (f.get("tbr") or 0), reverse=True)
    return out


def pick(formats, preset):
    if not formats:
        return None
    if preset == "auto":
        return sorted(formats, key=lambda f: (_h(f), (f.get("tbr") or 0),
                                             (f.get("fps") or 0)), reverse=True)[0]
    if preset == "1080p_high":
        cand = [f for f in formats if _h(f) <= 1080] or formats
        # 同分辨率下码率优先（1080P+/60帧 为大会员高码率档），其次帧率与 AVC 兼容性
        return sorted(cand, key=lambda f: ((_qn(f) in HIGH_BITRATE_QN),
                                           (f.get("tbr") or 0),
                                           (f.get("fps") or 0),
                                           "avc" in (f.get("vcodec") or "")),
                      reverse=True)[0]
    if preset == "1080p":
        cand = [f for f in formats if _h(f) <= 1080] or formats
        return sorted(cand, key=lambda f: ("avc" in (f.get("vcodec") or ""),
                                           _h(f), (f.get("tbr") or 0)), reverse=True)[0]
    if preset == "720p":
        cand = [f for f in formats if _h(f) <= 720] or formats
        return sorted(cand, key=lambda f: (_h(f), (f.get("tbr") or 0)), reverse=True)[0]
    return sorted(formats, key=lambda f: (f.get("tbr") or 0), reverse=True)[0]


def pick_audio(formats):
    if not formats:
        return None
    aac = [f for f in formats if "mp4a" in (f.get("acodec") or "") or f.get("ext") == "m4a"]
    return (aac or formats)[0]


def explain(info, vfmt, preset, login):
    """给出“为什么是这一档”的明确原因，供 UI 与日志展示。"""
    notes = []
    fmts = video_formats(info)
    if not fmts:
        return ["该视频没有可用的视频流（可能是付费/地区限制/已失效）"]
    if preset == "audio":
        return ["仅下载音频：" + (audio_formats(info)[0].get("acodec") if audio_formats(info) else "未知")]
    h = _h(vfmt)
    qn = _qn(vfmt)
    tbr = int(vfmt.get("tbr") or 0)
    if not login.get("ok") and h < 1080 and preset != "audio":
        notes.append("未检测到登录态，高清晰度受限；建议先抓取登录态再下载")
    if preset in ("1080p_high", "1080p", "720p"):
        need = {"1080p_high": 1080, "1080p": 1080, "720p": 720}[preset]
        if h < need:
            why = "未登录" if not login.get("ok") else (
                "该视频源最高仅 %dP" % h if not any(_h(f) >= need for f in fmts)
                else "清晰度受限（可能需要大会员，或该视频未提供）")
            notes.append(f"无法达到 {need}P，已回退到可用的最高 {h}P（原因：{why}）")
        if preset == "1080p_high" and h == 1080:
            has_high = any(_h(f) == 1080 and _qn(f) in HIGH_BITRATE_QN for f in fmts)
            if not has_high:
                notes.append("该视频未提供 1080P 高码率(1080P+/60帧) 源，已使用 1080P 最高可用码率")
            elif qn not in HIGH_BITRATE_QN:
                if not login.get("vip"):
                    notes.append("1080P 高码率(1080P+/60帧) 为大会员专享，当前账号非大会员，"
                                 f"已回退到 1080P {tbr}kbps")
                else:
                    notes.append(f"高码率源取流失败或不可用，已回退到 1080P {tbr}kbps")
    if preset == "auto":
        notes.append(f"最高画质优先：已选中可用最高档 {QN_NAMES.get(qn, f'{h}P')} · {tbr}kbps"
                     + ("（大会员档）" if qn in VIP_QN else ""))
    if qn in VIP_QN and not login.get("vip"):
        notes.append("提示：所选为大会员画质，若实际下载非该档说明身份未生效")
    if not notes:
        notes.append(f"已选择 {QN_NAMES.get(qn, str(h) + 'P')} {tbr}kbps")
    return notes


# --------------------------------------------------- 多线程分片下载引擎
class Cancelled(Exception):
    pass


def _probe(url, headers, timeout=20):
    h = dict(headers)
    h["Range"] = "bytes=0-0"
    req = urllib.request.Request(url, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            if r.status == 206:
                m = re.search(r"/(\d+)\s*$", r.headers.get("Content-Range") or "")
                if m:
                    return int(m.group(1)), True
            n = r.headers.get("Content-Length")
            return (int(n) if n and int(n) > 1 else None), False
    except urllib.error.HTTPError as e:
        if e.code == 416:
            return None, False
        raise


class Meter:
    """共享进度计量：跨分片汇总字节与瞬时速度。"""

    def __init__(self, base=0, total_all=None):
        self.lock = threading.Lock()
        self.done = 0
        self.base = base
        self.total_all = total_all
        self.samples = deque(maxlen=16)
        self.t0 = time.time()

    def add(self, n):
        with self.lock:
            self.done += n
            now = time.time()
            self.samples.append((now, self.done))
            while len(self.samples) > 2 and now - self.samples[0][0] > 2.5:
                self.samples.popleft()

    def speed(self):
        with self.lock:
            if len(self.samples) < 2:
                return 0.0
            (t0, b0), (t1, b1) = self.samples[0], self.samples[-1]
            return (b1 - b0) / max(1e-3, t1 - t0)

    def snapshot(self):
        with self.lock:
            got = self.base + self.done
        sp = self.speed()
        tot = self.total_all
        eta = (tot - got) / sp if (tot and sp > 1) else None
        return {"downloaded": got, "total": tot, "speed": sp, "eta": eta}


def download_stream(url, headers, path, connections, meter, stop, retries=3):
    """分片多连接下载单个流；支持断点续传（.state 记录已完成分片）。"""
    total, ranged = _probe(url, headers)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    state_path = path.with_suffix(path.suffix + ".state")

    if not total or not ranged or connections <= 1:
        return _single_stream(url, headers, path, meter, stop, retries)

    seg = max(2 << 20, total // max(1, connections * 6))
    nseg = max(1, math.ceil(total / seg))
    if nseg > 512:
        nseg = 512
        seg = math.ceil(total / nseg)

    done = set()
    if path.exists() and path.stat().st_size == total and state_path.exists():
        try:
            st = json.loads(state_path.read_text("utf-8"))
            if st.get("total") == total:
                done = set(st.get("done") or [])
        except Exception:
            done = set()
    if path.exists() and path.stat().st_size != total:
        path.unlink(missing_ok=True)
    if not path.exists():
        with open(path, "wb") as f:
            f.truncate(total)

    # 续传时把已下载字节计入进度基数
    if done:
        meter.base += sum(min(seg, total - i * seg) for i in done)

    pending = [i for i in range(nseg) if i not in done]
    lock = threading.Lock()
    errors = []

    def save_state():
        try:
            state_path.write_text(json.dumps({"total": total, "done": sorted(done)}), "utf-8")
        except Exception:
            pass

    def worker():
        while True:
            with lock:
                if not pending or stop.is_set() or errors:
                    return
                i = pending.pop()
            start = i * seg
            end = min(total, start + seg) - 1
            try:
                _fetch(url, headers, start, end, path, retries, stop, meter.add)
                with lock:
                    done.add(i)
                    if len(done) % 8 == 0 or len(done) == nseg:
                        save_state()
            except Cancelled:
                return
            except Exception as e:  # noqa: BLE001
                with lock:
                    errors.append(e)
                return

    threads = [threading.Thread(target=worker, daemon=True)
               for _ in range(min(connections, max(1, len(pending))))]
    [t.start() for t in threads]
    [t.join() for t in threads]

    if stop.is_set():
        save_state()
        raise Cancelled()
    if errors:
        save_state()
        raise errors[0]
    save_state()
    if path.stat().st_size != total:
        raise IOError(f"文件大小不一致：{path.stat().st_size}/{total}")
    state_path.unlink(missing_ok=True)


def _fetch(url, headers, start, end, path, retries, stop, on_bytes):
    last = None
    for attempt in range(retries + 1):
        if stop.is_set():
            raise Cancelled()
        try:
            h = dict(headers)
            h["Range"] = f"bytes={start}-{end}"
            req = urllib.request.Request(url, headers=h)
            with urllib.request.urlopen(req, timeout=30) as r:
                if r.status != 206:
                    raise IOError(f"服务器忽略 Range（HTTP {r.status}）")
                left = end - start + 1
                with open(path, "r+b") as f:
                    f.seek(start)
                    while left > 0:
                        if stop.is_set():
                            raise Cancelled()
                        buf = r.read(min(1 << 18, left))
                        if not buf:
                            raise IOError("连接提前中断")
                        f.write(buf)
                        left -= len(buf)
                        on_bytes(len(buf))
            return
        except Cancelled:
            raise
        except Exception as e:  # noqa: BLE001
            last = e
            if attempt >= retries:
                break
            time.sleep(1.2 * (attempt + 1))
    raise last


def _single_stream(url, headers, path, meter, stop, retries):
    last = None
    for attempt in range(retries + 1):
        if stop.is_set():
            raise Cancelled()
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=30) as r, open(path, "wb") as f:
                while True:
                    if stop.is_set():
                        raise Cancelled()
                    buf = r.read(1 << 18)
                    if not buf:
                        break
                    f.write(buf)
                    meter.add(len(buf))
            return
        except Cancelled:
            raise
        except Exception as e:  # noqa: BLE001
            last = e
            if attempt >= retries:
                break
            time.sleep(1.2 * (attempt + 1))
    raise last


# ------------------------------------------------------------------- 合流
def ffmpeg_exe():
    p = shutil.which("ffmpeg")
    if p:
        return p
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


def merge(video, audio, out, stop):
    ff = ffmpeg_exe()
    if not ff:
        raise RuntimeError("未找到 ffmpeg，无法合并音视频（pip install imageio-ffmpeg）")
    cmd = [ff, "-hide_banner", "-loglevel", "error", "-y", "-i", str(video)]
    if audio:
        cmd += ["-i", str(audio)]
    cmd += ["-c", "copy"]
    if audio:
        cmd += ["-map", "0:v:0", "-map", "1:a:0"]
    cmd += [str(out)]
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         creationflags=CREATE_NO_WINDOW)
    while p.poll() is None:
        if stop.is_set():
            p.kill()
            raise Cancelled()
        time.sleep(0.2)
    if p.returncode != 0:
        err = (p.stderr.read() or b"").decode("utf-8", "replace").strip()
        raise RuntimeError("ffmpeg 合并失败：" + (err[-400:] or f"code {p.returncode}"))


# ------------------------------------------------------------------ 引擎
class Engine:
    def __init__(self, cfg, session):
        self.cfg = cfg
        self.session = session
        self.tasks = {}
        self.order = []
        self.lock = threading.RLock()
        self.cv = threading.Condition(self.lock)
        self.stops = {}
        self.logs = deque(maxlen=300)
        self.out_dir = Path(cfg["output_dir"])
        if not self.out_dir.is_absolute():
            self.out_dir = (ROOT / self.out_dir).resolve()
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self.parts_dir = self.out_dir / ".parts"
        self.workers = []
        self._started = False
        self.capture_lock = threading.Lock()
        self.capturing = ""       # 正在进行的抓取模式，供界面显示
        self.purge_cache()        # 启动即清掉上次崩溃/中断留下的孤儿半成品

    # --- 日志
    def log(self, msg, level="info"):
        line = {"t": time.strftime("%H:%M:%S"), "level": level, "msg": str(msg)[:500]}
        with self.lock:
            self.logs.append(line)
        print(f"[{line['t']}] {msg}", flush=True)

    # --- 队列
    def start_workers(self):
        if self._started:
            return
        self._started = True
        for i in range(max(1, int(self.cfg["workers"]))):
            t = threading.Thread(target=self._worker, name=f"w{i}", daemon=True)
            t.start()
            self.workers.append(t)

    def enqueue(self, text, preset=None, format_id=None, pages="all"):
        preset = preset or self.cfg["quality"]
        url = normalize_input(text)
        info = resolve(self.cfg, url)
        entries = []
        if info.get("_type") == "playlist" or info.get("entries"):
            es = [e for e in (info.get("entries") or []) if e]
            es = es[: int(self.cfg["max_playlist_items"])]
            want = parse_page_selector(pages, len(es))
            if not want:
                raise ValueError(f"分P选择无效：{pages}（该视频共 {len(es)} P，"
                                 f"可填 3 / p3 / 1-5 / 1,3,5）")
            sel = [(i, es[i - 1]) for i in want]
            for i, e in sel:
                entries.append({"url": e.get("webpage_url") or e.get("url"),
                                "title": e.get("title") or "", "bvid": e.get("id") or "",
                                "page": i, "total": len(es)})
        else:
            entries.append({"url": info.get("webpage_url") or url,
                            "title": info.get("title") or "", "bvid": info.get("id") or ""})
        if not entries:
            raise ValueError("未解析到任何视频条目")

        created = []
        for e in entries:
            with self.lock:
                dup = next((t for t in self.tasks.values()
                            if t["url"] == e["url"] and t["preset"] == preset
                            and t["status"] in ("queued", "running")), None)
                if dup:
                    created.append({"id": dup["id"], "dup": True, "title": dup["title"]})
                    continue
            tid = uuid.uuid4().hex[:8]
            task = {
                "id": tid, "url": e["url"], "bvid": e["bvid"], "title": e["title"] or "(解析中)",
                "uploader": "", "cover": "", "duration": 0, "preset": preset,
                "format_id": format_id, "status": "queued", "phase": "排队中",
                "downloaded": 0, "total": None, "percent": None, "speed": 0,
                "eta": None, "file": "", "quality": "", "notes": [], "error": "",
                "attempts": 0, "created": time.time(), "finished": None,
            }
            with self.lock:
                self.tasks[tid] = task
                self.order.append(tid)
                self.cv.notify()
            created.append({"id": tid, "dup": False, "title": task["title"]})
        self.log(f"入队 {len([c for c in created if not c['dup']])} 个任务：{url}", "ok")
        return created

    def cancel(self, tid):
        purge = False
        with self.lock:
            t = self.tasks.get(tid)
            if not t:
                return False
            if t["status"] in ("queued", "retrying"):
                t["status"] = "canceled"
                t["phase"] = "已取消"
                t["finished"] = time.time()
                self.stops.setdefault(tid, threading.Event()).set()
                purge = True
            elif t["status"] == "running":
                self.stops.setdefault(tid, threading.Event()).set()
                return True
            else:
                return False
        if purge:            # 未开工的任务：立即回收可能存在的旧半成品
            self._drop_parts(tid)
        return True

    def retry(self, tid):
        with self.lock:
            t = self.tasks.get(tid)
            if not t or t["status"] not in ("failed", "canceled"):
                return False
            t.update(status="queued", phase="排队中", error="", attempts=0,
                     downloaded=0, total=None, percent=None, speed=0, eta=None,
                     finished=None)
            self.stops.pop(tid, None)
            self.cv.notify()
            return True

    def clear_finished(self):
        with self.lock:
            keep, gone = [], []
            for tid in self.order:
                t = self.tasks.get(tid)
                if t and t["status"] in ("done", "canceled", "failed"):
                    self.tasks.pop(tid, None)
                    self.stops.pop(tid, None)
                    gone.append(tid)
                else:
                    keep.append(tid)
            self.order = keep
        if gone:                      # 顺手回收这些任务的半成品
            self.purge_cache()
        return len(gone)

    # --- 缓存清理
    @staticmethod
    def _dir_size(path):
        total = 0
        for p in Path(path).rglob("*"):
            try:
                if p.is_file():
                    total += p.stat().st_size
            except OSError:
                pass
        return total

    def _drop_parts(self, tid):
        """删除单个任务的半成品（取消时调用；keep_parts 开启则不删）。"""
        if not self.cfg.get("cancel_purge_parts", True) or self.cfg.get("keep_parts"):
            return 0
        freed = 0
        d = self.parts_dir / tid
        if d.exists():
            freed += self._dir_size(d)
            shutil.rmtree(d, ignore_errors=True)
        for p in self.out_dir.rglob(f"*.{tid}.merging.*"):
            try:
                freed += p.stat().st_size
                p.unlink()
            except OSError:
                pass
        try:
            self.parts_dir.rmdir()
        except OSError:
            pass
        if freed:
            self.log(f"已删除取消任务的半成品：释放 {human(freed)}", "warn")
        return freed

    def purge_cache(self):
        """删除已取消/失败/已完成任务的半成品与合并残留，保留进行中任务。"""
        with self.lock:
            active = {tid for tid, t in self.tasks.items()
                      if t["status"] in ("queued", "running", "retrying")}
        freed = removed = 0
        if self.parts_dir.exists():
            for d in list(self.parts_dir.iterdir()):
                if d.is_dir() and d.name in active:
                    continue
                freed += self._dir_size(d)
                if d.is_dir():
                    shutil.rmtree(d, ignore_errors=True)
                else:
                    d.unlink(missing_ok=True)
                removed += 1
            try:
                self.parts_dir.rmdir()
            except OSError:
                pass
        for p in self.out_dir.rglob("*.merging.*"):   # ffmpeg 中断留下的临时文件
            try:
                freed += p.stat().st_size
                p.unlink()
                removed += 1
            except OSError:
                pass
        if removed:
            self.log(f"缓存清理：删除 {removed} 项半成品，释放 {human(freed)}", "ok")
        return {"removed": removed, "freed": freed}

    # --- 工作线程
    def _worker(self):
        while True:
            with self.cv:
                tid = next((i for i in self.order
                            if self.tasks[i]["status"] == "queued"), None)
                if not tid:
                    self.cv.wait(timeout=1.0)
                    continue
                task = self.tasks[tid]
                task["status"] = "running"
                task["phase"] = "解析中"
                stop = threading.Event()
                self.stops[tid] = stop
            try:
                self._run(task, stop)
            except Cancelled:
                with self.lock:
                    task.update(status="canceled", phase="已取消", speed=0, eta=None,
                                finished=time.time())
                self.log(f"已取消：{task['title']}", "warn")
                self._drop_parts(tid)
            except Exception as e:  # noqa: BLE001
                with self.lock:
                    task["attempts"] += 1
                    enough = task["attempts"] > int(self.cfg["retries"])
                    task["error"] = str(e)[:300]
                    task["speed"] = 0
                    task["eta"] = None
                    if enough or stop.is_set():
                        task.update(status="failed", phase="失败", finished=time.time())
                if task["status"] == "failed":
                    self.log(f"失败：{task['title']} — {task['error']}", "err")
                else:
                    wait = min(20, 3 * task["attempts"])
                    self.log(f"重试 {task['attempts']}/{self.cfg['retries']}："
                             f"{task['title']}（{wait}s 后）— {e}", "warn")
                    # 用 retrying 而不是 queued：退避期间不被工作线程重新摘走
                    with self.lock:
                        task.update(status="retrying", phase=f"等待重试({wait}s)")
                    deadline = time.time() + wait
                    while time.time() < deadline:
                        if stop.is_set():
                            break
                        time.sleep(0.2)
                    with self.lock:
                        if task["status"] == "retrying":
                            task.update(status="queued", phase="排队中")
                            self.cv.notify()
                        elif task["status"] == "canceled":
                            task["finished"] = time.time()

    def _run(self, task, stop):
        cfg = self.cfg
        preset = task["preset"]
        info = resolve(cfg, task["url"])
        if info.get("_type") == "playlist" and info.get("entries"):
            info = [e for e in info["entries"] if e][0]
        with self.lock:
            task["title"] = info.get("title") or task["title"]
            task["uploader"] = info.get("uploader") or info.get("channel") or ""
            task["bvid"] = info.get("id") or task["bvid"]
            task["duration"] = info.get("duration") or 0
            task["cover"] = info.get("thumbnail") or ""

        login = self.session.info
        fmts = video_formats(info)
        auds = audio_formats(info)
        if not fmts and not auds:
            raise RuntimeError("无可下载流（付费/地区限制/需大会员或链接失效）")

        if preset == "audio":
            vfmt = None
            afmt = pick_audio(auds)
        else:
            if task.get("format_id"):
                vfmt = next((f for f in fmts if str(f.get("format_id")) == str(task["format_id"])), None)
            else:
                vfmt = None
            if vfmt is None:
                vfmt = pick(fmts, preset)
            afmt = pick_audio(auds)

        notes = explain(info, vfmt or (fmts[0] if fmts else {"height": 0}), preset, login)
        with self.lock:
            task["notes"] = notes
            task["quality"] = _label(vfmt) if vfmt else (
                "仅音频 " + (afmt.get("acodec") or "m4a") if afmt else "-")
        if vfmt and (_qn(vfmt) in VIP_QN) and not login.get("vip"):
            self.log(f"{task['title']}：所选为大会员画质，账号非会员，可能被降级", "warn")

        # 目标路径
        date = (info.get("upload_date") or time.strftime("%Y%m%d"))
        qtag = ("1080P高码率" if vfmt and _qn(vfmt) in HIGH_BITRATE_QN else
                (f"{_h(vfmt)}P" if vfmt else "audio"))
        rel = cfg["filename_template"].format(
            uploader=sanitize(task["uploader"] or "未知UP主", 40),
            date=date, bvid=task["bvid"] or "unknown",
            title=sanitize(task["title"], 80), quality=qtag,
            height=_h(vfmt) if vfmt else 0,
            tbr=int((vfmt or {}).get("tbr") or 0),
        )
        ext = "m4a" if preset == "audio" else "mp4"
        out = self.out_dir.joinpath(*[sanitize(s, 90) for s in rel.split("/")])
        out = out.with_name(out.name + "." + ext)
        with self.lock:
            task["file"] = str(out)

        if cfg["skip_existing"] and out.exists() and out.stat().st_size > 1024:
            with self.lock:
                task.update(status="done", phase="已存在，跳过", percent=100,
                            file=str(out), finished=time.time(),
                            notes=notes + ["目标文件已存在，跳过下载"])
            self.log(f"跳过已存在：{out.name}", "ok")
            return

        out.parent.mkdir(parents=True, exist_ok=True)
        parts = self.parts_dir / task["id"]
        parts.mkdir(parents=True, exist_ok=True)
        vpath = parts / "v.m4s"
        apath = parts / "a.m4s"

        vsize = (vfmt or {}).get("filesize") or (vfmt or {}).get("filesize_approx") or 0
        asize = (afmt or {}).get("filesize") or (afmt or {}).get("filesize_approx") or 0
        total_all = (vsize + asize) if (vsize and asize) else (vsize or asize or None)
        meter = Meter(0, total_all)

        with self.lock:
            task["phase"] = "下载音频流" if preset == "audio" else "下载视频流"
            task["total"] = total_all
            task["percent"] = 0
        self.log(f"开始：{task['title']} [{task['quality']}]", "info")

        pump_stop = threading.Event()

        def pump():
            while not pump_stop.is_set():
                s = meter.snapshot()
                with self.lock:
                    task.update(downloaded=s["downloaded"], speed=s["speed"],
                                eta=s["eta"], total=s["total"])
                    if s["total"]:
                        task["percent"] = round(min(99.9, s["downloaded"] * 100 / s["total"]), 1)
                pump_stop.wait(0.4)

        hdr = dict(vfmt.get("http_headers") or {}) if vfmt else dict(afmt.get("http_headers") or {})
        hdr.setdefault("User-Agent", UA)
        hdr.setdefault("Referer", "https://www.bilibili.com/")

        pt = threading.Thread(target=pump, daemon=True)
        pt.start()
        try:
            if vfmt:
                download_stream(vfmt["url"], dict(vfmt.get("http_headers") or hdr), vpath,
                                int(cfg["connections"]), meter, stop, int(cfg["retries"]))
                if afmt:
                    with self.lock:
                        task["phase"] = "下载音频流"
                    download_stream(afmt["url"], dict(afmt.get("http_headers") or hdr), apath,
                                    min(4, int(cfg["connections"])), meter, stop,
                                    int(cfg["retries"]))
            else:
                download_stream(afmt["url"], dict(afmt.get("http_headers") or hdr), apath,
                                int(cfg["connections"]), meter, stop, int(cfg["retries"]))
        finally:
            pump_stop.set()
            pt.join(timeout=1.5)

        with self.lock:
            task["phase"] = "合并中"
            task["percent"] = 99.5
            task["speed"] = 0
            task["eta"] = None

        tmp_out = out.with_name(f"{out.stem}.{task['id']}.merging{out.suffix}")
        if preset == "audio":
            shutil.move(str(apath), str(tmp_out))
        else:
            merge(vpath, apath if afmt else None, tmp_out, stop)
        os.replace(tmp_out, out)

        for p in (vpath, apath):
            p.unlink(missing_ok=True)
        if not cfg["keep_parts"]:
            for p in parts.glob("*"):
                p.unlink(missing_ok=True)
            try:
                parts.rmdir()
                self.parts_dir.rmdir()      # .parts 为空时一并移除
            except OSError:
                pass

        size = out.stat().st_size
        with self.lock:
            task.update(status="done", phase="已完成", percent=100, speed=0, eta=0,
                        finished=time.time(), total=size, downloaded=size)
        self.log(f"完成：{out.name}（{human(size)}）", "ok")

    # --- 登录态抓取
    def capture(self, mode="reuse", wait=None):
        import browser_session
        if not self.capture_lock.acquire(blocking=False):
            return {"ok": False, "error": "已有登录态抓取正在进行，请稍候"}
        self.capturing = mode
        try:
            wait = int(wait or self.cfg.get("auto_capture_wait") or 150)
            self.log(f"开始抓取登录态（{'复用已登录' if mode == 'reuse' else '独立登录窗口'}）…")
            _, meta = browser_session.capture(self.cfg, ROOT, mode, wait_login=wait,
                                              log=lambda m: self.log(str(m)))
            s = self.session.refresh()
            self.log(f"登录态已就绪：{meta['count']} 条 Cookie，"
                     f"{'已登录 ' + s['uname'] if s['ok'] else '但检测未登录'}",
                     "ok" if s["ok"] else "warn")
            return {"ok": bool(s.get("ok")), "login": s, "meta": meta}
        except Exception as e:  # noqa: BLE001
            self.log(f"抓取失败：{e}", "err")
            return {"ok": False, "error": str(e),
                     "login": self.session.refresh() if self.session.jar else None}
        finally:
            self.capturing = ""
            self.capture_lock.release()

    def auto_login(self):
        """启动时自动做一次登录态检测；无效则自动抓一次（复用 → 独立窗口）。"""
        if not self.cfg.get("auto_capture", True):
            return
        s = self.session.info
        if s.get("ok"):
            self.log(f"登录态有效：{s.get('uname')}"
                     f"（{'大会员' if s.get('vip') else '非大会员'}）", "ok")
            return
        self.log("未检测到有效登录态，自动抓取一次…", "warn")
        r = self.capture("reuse")
        if r.get("ok"):
            return
        err = str(r.get("error") or "")
        if "正在运行" in err or "独占锁定" in err:
            self.log("Edge 正在运行，自动改用独立登录窗口（无需关闭浏览器）", "warn")
        else:
            self.log("复用已登录失败，自动打开登录窗口等待扫码", "warn")
        r2 = self.capture("window")
        if not r2.get("ok"):
            self.log("自动获取登录态未成功，可稍后点“抓取登录态”重试", "warn")

    def set_output_dir(self, path):
        """手动切换素材目录：校验 → 建目录 → 写权限探测 → 落盘配置。"""
        raw = os.path.expandvars(str(path or "").strip().strip('"').strip("'"))
        if not raw:
            raise ValueError("目录路径不能为空")
        p = Path(raw).expanduser()
        if not p.is_absolute():
            p = (ROOT / p).resolve()
        with self.lock:
            active = [t for t in self.tasks.values()
                      if t["status"] in ("queued", "running", "retrying")]
        if active:
            raise RuntimeError(f"还有 {len(active)} 个任务在排队/下载，请先等它们完成或取消，再切换目录")
        try:
            p.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            raise RuntimeError(f"无法创建目录：{e}")
        probe = p / f".bilifetch_write_{uuid.uuid4().hex[:6]}"
        try:
            probe.write_text("ok", "utf-8")
            probe.unlink()
        except OSError as e:
            raise RuntimeError(f"目录不可写：{e}")
        self.out_dir = p
        self.parts_dir = p / ".parts"
        self.cfg["output_dir"] = str(p)
        save_config(self.cfg)
        self.log(f"输出目录已切换为：{p}", "ok")
        return str(p)

    def list_dirs(self, path=""):
        """目录浏览：空路径返回盘符列表，否则返回该目录的子目录。"""
        import string
        raw = os.path.expandvars(str(path or "").strip().strip('"'))
        if not raw:
            drives = [f"{d}:\\" for d in string.ascii_uppercase
                      if Path(f"{d}:\\").exists()]
            return {"path": "", "parent": "", "drives": True, "dirs": drives}
        base = Path(raw).expanduser()
        if not base.exists() or not base.is_dir():
            raise RuntimeError(f"目录不存在：{base}")
        dirs = []
        try:
            for c in sorted(base.iterdir(), key=lambda x: x.name.lower()):
                try:
                    if c.is_dir() and not c.name.startswith("."):
                        dirs.append(str(c))
                except OSError:
                    continue
        except PermissionError:
            raise RuntimeError(f"没有权限访问：{base}")
        parent = str(base.parent) if base.parent != base else ""
        return {"path": str(base), "parent": parent, "drives": False, "dirs": dirs}

    def import_cookies(self, cookies):
        """浏览器扩展经 cookies 权限读到的登录态，导入为本地 cookies.txt。"""
        import browser_session
        norm = []
        for c in (cookies or []):
            dom = str(c.get("domain") or "")
            name = str(c.get("name") or "")
            if not dom or not name:
                continue
            norm.append({
                "domain": dom, "name": name, "value": c.get("value") or "",
                "path": c.get("path") or "/",
                "expires": c.get("expirationDate") or c.get("expires") or 0,
                "hostOnly": bool(c.get("hostOnly")) if "hostOnly" in c
                else not dom.startswith("."),
            })
        if not norm:
            raise ValueError("没有收到任何 Cookie")
        if not any(x["name"] == "SESSDATA" and x["value"] for x in norm):
            raise RuntimeError("浏览器中没有 B 站登录态（缺 SESSDATA），请先登录 bilibili.com")
        browser_session.to_netscape(norm, self.session.cache)
        try:
            os.chmod(self.session.cache, 0o600)
        except Exception:
            pass
        s = self.session.refresh()
        self.log(f"已从浏览器扩展导入登录态：{len(norm)} 条 Cookie，"
                 f"{'已登录 ' + s['uname'] if s['ok'] else '但校验未登录'}", "ok")
        return {"ok": bool(s.get("ok")), "login": s, "count": len(norm)}

    # --- 状态
    def snapshot(self):
        with self.lock:
            tasks = []
            for tid in self.order:
                t = self.tasks.get(tid)
                if not t:
                    continue
                tasks.append({k: t[k] for k in t})
            return {
                "login": self.session.info,
                "cookie_error": self.session.err,
                "capturing": self.capturing,
                "tasks": tasks,
                "logs": list(self.logs)[-120:],
                "config": {k: self.cfg[k] for k in
                           ("browser", "profile", "workers", "connections", "retries",
                            "quality", "output_dir", "skip_existing", "keep_parts",
                            "auto_capture", "auto_capture_wait", "cancel_purge_parts")},
                "output_dir": str(self.out_dir),
                "ffmpeg": bool(ffmpeg_exe()),
            }

    def probe(self, text):
        url = normalize_input(text)
        info = resolve(self.cfg, url)
        entries = None
        if info.get("_type") == "playlist" and info.get("entries"):
            _es = [e for e in info["entries"] if e][: int(self.cfg["max_playlist_items"])]
            entries = [{"index": i, "title": e.get("title"), "bvid": e.get("id"),
                        "url": e.get("webpage_url") or e.get("url"),
                        "duration": e.get("duration") or 0}
                       for i, e in enumerate(_es, 1)]
            info = _es[0]
        cur = 0
        m = re.search(r"[?&]p=(\d+)", url)
        if m:
            cur = int(m.group(1))
        fmts = video_formats(info)
        auds = audio_formats(info)
        opts = []
        for f in fmts:
            opts.append({"format_id": str(f.get("format_id")), "label": _label(f),
                         "height": _h(f), "tbr": int(f.get("tbr") or 0),
                         "size": f.get("filesize") or f.get("filesize_approx"),
                         "high": _qn(f) in VIP_QN})
        default = pick(fmts, self.cfg["quality"])
        if auds:
            opts.append({"format_id": str(auds[0].get("format_id")),
                         "label": "仅音频 · " + (auds[0].get("acodec") or "m4a") +
                                  f" · {int(auds[0].get('tbr') or 0)}kbps",
                         "height": 0, "tbr": int(auds[0].get("tbr") or 0),
                         "size": auds[0].get("filesize") or auds[0].get("filesize_approx"),
                         "high": False, "audio_only": True})
        return {
            "url": info.get("webpage_url") or url,
            "title": info.get("title"), "uploader": info.get("uploader"),
            "bvid": info.get("id"), "duration": info.get("duration") or 0,
            "cover": info.get("thumbnail") or "",
            "options": opts,
            "default_format": str(default.get("format_id")) if default else "",
            "notes": explain(info, default, self.cfg["quality"], self.session.info),
            "playlist": entries,
            "current_page": cur,
            "login": self.session.info,
        }


# --------------------------------------------------------------- HTTP 服务
class Handler(BaseHTTPRequestHandler):
    engine: Engine = None
    server_version = "BiliFetch/1.0"

    def log_message(self, fmt, *args):
        pass

    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Allow-Private-Network", "true")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Allow-Private-Network", "true")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception:
            return {}

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        if path == "/favicon.ico":
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if path in ("/", "/index.html"):
            f = WEB_DIR / "index.html"
            if not f.exists():
                return self._json({"error": "web/index.html 缺失"}, 500)
            body = f.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/api/state":
            return self._json(self.engine.snapshot())
        if path == "/api/ping":
            return self._json({"ok": True, "app": "BiliFetch", "ffmpeg": bool(ffmpeg_exe()),
                               "output_dir": str(self.engine.out_dir)})
        if path == "/api/ls":
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            try:
                return self._json(self.engine.list_dirs((q.get("path") or [""])[0]))
            except Exception as e:  # noqa: BLE001
                return self._json({"error": str(e)}, 400)
        m = re.match(r"^/api/file/([0-9a-f]+)$", path)
        if m:
            t = self.engine.tasks.get(m.group(1))
            if not t or not t.get("file") or not Path(t["file"]).exists():
                return self._json({"error": "文件不存在"}, 404)
            p = Path(t["file"])
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Disposition",
                             "attachment; filename*=UTF-8''" +
                             urllib.parse.quote(p.name))
            self.send_header("Content-Length", str(p.stat().st_size))
            self.end_headers()
            with open(p, "rb") as fh:
                shutil.copyfileobj(fh, self.wfile, 1 << 20)
            return
        return self._json({"error": "not found"}, 404)

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        body = self._body()
        try:
            if path == "/api/probe":
                return self._json(self.engine.probe(body.get("input", "")))
            if path == "/api/tasks":
                created = self.engine.enqueue(body.get("input", ""),
                                              body.get("preset"),
                                              body.get("format_id") or None,
                                              body.get("pages", "all"))
                return self._json({"created": created})
            if path == "/api/login":
                return self._json(self.engine.session.refresh())
            if path == "/api/capture":
                return self._json(self.engine.capture(body.get("mode", "reuse")))
            if path == "/api/clear":
                n = self.engine.clear_finished()
                return self._json({"ok": True, "removed": n})
            if path == "/api/purge":
                return self._json(self.engine.purge_cache())
            if path == "/api/config":
                newdir = self.engine.set_output_dir(body.get("output_dir", ""))
                return self._json({"ok": True, "output_dir": newdir})
            if path == "/api/session/import":
                return self._json(self.engine.import_cookies(body.get("cookies") or []))
            if path == "/api/openout":
                target = str(self.engine.out_dir)
                if os.name == "nt":
                    subprocess.Popen(["explorer", target])
                else:
                    webbrowser.open(Path(target).as_uri())
                return self._json({"ok": True})
            m = re.match(r"^/api/tasks/([0-9a-f]+)/(cancel|retry|open)$", path)
            if m:
                tid, act = m.group(1), m.group(2)
                if act == "cancel":
                    return self._json({"ok": self.engine.cancel(tid)})
                if act == "retry":
                    return self._json({"ok": self.engine.retry(tid)})
                t = self.engine.tasks.get(tid)
                if t and t.get("file"):
                    p = Path(t["file"])
                    target = p if p.exists() else self.engine.out_dir
                    if os.name == "nt":
                        subprocess.Popen(["explorer", "/select,", str(target)])
                    else:
                        webbrowser.open(target.as_uri())
                    return self._json({"ok": True})
                return self._json({"ok": False}, 404)
            return self._json({"error": "not found"}, 404)
        except Cancelled:
            return self._json({"error": "已取消"}, 400)
        except (ValueError, RuntimeError) as e:
            return self._json({"error": str(e)}, 400)   # 校验类错误，不写错误日志
        except Exception as e:  # noqa: BLE001
            self.engine.log(f"接口错误 {path}: {e}", "err")
            return self._json({"error": str(e)}, 400)


def serve(cfg):
    session = Session(cfg)
    print("正在检测登录状态…", flush=True)
    s = session.refresh()
    print(f"登录：{s['msg']}  {('用户=' + s['uname']) if s['uname'] else ''} "
          f"{'（大会员）' if s['vip'] else ''}", flush=True)
    engine = Engine(cfg, session)
    engine.start_workers()
    Handler.engine = engine
    # 后台自动检测并抓一次登录态，避免阻塞服务启动
    threading.Thread(target=engine.auto_login, name="auto-login", daemon=True).start()
    port = int(cfg["port"])
    for p in range(port, port + 12):
        try:
            httpd = ThreadingHTTPServer((cfg["host"], p), Handler)
            break
        except OSError:
            continue
    else:
        sys.exit("端口被占用，请修改 config.json 的 port")
    url = f"http://{cfg['host']}:{p}/"
    print(f"控制台：{url}\n输出目录：{engine.out_dir}\n按 Ctrl+C 退出", flush=True)
    if cfg.get("auto_open_browser", True) and not os.environ.get("BILIFETCH_NO_OPEN"):
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已退出")


def cli(cfg, args):
    session = Session(cfg)
    if args.cmd == "login":
        print(json.dumps(session.refresh(), ensure_ascii=False, indent=2))
        return
    engine = Engine(cfg, session)
    session.refresh()
    if args.cmd == "probe":
        print(json.dumps(engine.probe(args.input), ensure_ascii=False, indent=2))
        return
    if args.cmd == "add":
        created = engine.enqueue(args.input, args.quality)
        ids = [c["id"] for c in created]
        engine.start_workers()
        last = 0.0
        while True:
            alive = any(engine.tasks[i]["status"] in ("queued", "running") for i in ids)
            now = time.time()
            if now - last > 1:
                last = now
                for i in ids:
                    t = engine.tasks[i]
                    pct = f"{t['percent']}%" if t["percent"] is not None else human(t["downloaded"])
                    print(f"[{t['status']}] {t['title'][:40]} {t['phase']} {pct} "
                          f"{human(t['speed'])}/s {t['error']}", flush=True)
            if not alive:
                break
            time.sleep(0.5)
        ok = all(engine.tasks[i]["status"] == "done" for i in ids)
        sys.exit(0 if ok else 1)


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    ap = argparse.ArgumentParser(description="复用浏览器登录态下载 B 站视频（1080P 高码率优先）")
    ap.add_argument("cmd", nargs="?", default="serve",
                    choices=["serve", "login", "add", "probe"])
    ap.add_argument("input", nargs="?", default="")
    ap.add_argument("--quality", default=None,
                    choices=["auto", "1080p_high", "1080p", "720p", "audio"])
    args = ap.parse_args()
    cfg = load_config()
    if args.cmd == "serve":
        serve(cfg)
    else:
        if args.cmd in ("add", "probe") and not args.input:
            sys.exit("用法：python bilidl.py add <链接或BV号> [--quality 1080p_high]")
        cli(cfg, args)


if __name__ == "__main__":
    main()
