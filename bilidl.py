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
import socket
import errno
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
CONFIG_LOCK = threading.RLock()   # 配置读改写/原子写互斥（配对登记与其它保存并发时不丢更新）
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
    "access_token": "",             # API 访问令牌；绑定非回环地址时自动生成（?token=xxx / X-BF-Token）
    "pair_secret": "",              # 扩展配对码（未设 access_token 时使用；serve 首次启动自动生成）
    "browse_roots": [],             # 目录浏览额外允许的根目录（默认只允许 用户目录/输出目录/工具目录）
    "paired_extensions": [],        # 已通过配对码证明身份并登记的扩展 ID（仅这些 chrome-extension Origin 被信任）
    "paired_secret_fp": "",         # 登记 paired_extensions 时的配对码指纹；轮换配对码后旧登记自动失效
}

QN_NAMES = {127: "8K", 126: "杜比视界", 125: "HDR", 120: "4K", 116: "1080P60",
            112: "1080P+高码率", 80: "1080P", 74: "720P60", 64: "720P",
            32: "480P", 16: "360P"}
HIGH_BITRATE_QN = (112, 116, 125, 126)   # 大会员画质档
VIP_QN = {74, 112, 116, 120, 125, 126, 127}   # 需大会员身份的档位
VALID_PRESETS = ("auto", "1080p_high", "1080p", "720p", "audio")


# ---------------------------------------------------------------- 基础工具
CONFIG_RULES = {
    "browser": ("choice", ("edge", "chrome", "firefox", "none")),
    "profile": ("text", None),                       # 空字符串回落为 Default
    "cookies_file": ("str", None),
    "output_dir": ("text", None),
    "host": ("text", None),
    "port": ("int", (1, 65535)),
    "workers": ("int", (1, 16)),
    "connections": ("int", (1, 64)),
    "retries": ("int", (0, 10)),
    "quality": ("choice", ("auto", "1080p_high", "1080p", "720p", "audio")),
    "filename_template": ("text", None),
    "skip_existing": ("bool", None),
    "keep_parts": ("bool", None),
    "max_playlist_items": ("int", (1, 1000)),
    "auto_open_browser": ("bool", None),
    "auto_capture": ("bool", None),
    "auto_capture_wait": ("int", (5, 3600)),
    "cancel_purge_parts": ("bool", None),
    "access_token": ("token", None),
    "pair_secret": ("token", None),
    "browse_roots": ("strlist", None),
    "paired_extensions": ("strlist", None),
    "paired_secret_fp": ("str", None),
}
TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{16,128}")
NONCE_RE = re.compile(r"[A-Za-z0-9_-]{16,128}")
EXT_ID_RE = re.compile(r"[a-p]{32}")
TRUE_WORDS = ("1", "true", "yes", "on")
FALSE_WORDS = ("0", "false", "no", "off")


def validate_config(cfg, warns=None):
    """类型/范围校验：非法项回退默认值并记入 warns，而不是让程序在中途炸掉。"""
    warns = warns if warns is not None else []
    for key, (kind, rule) in CONFIG_RULES.items():
        v = cfg.get(key, DEFAULTS[key])
        ok, val = True, v
        if kind == "int":
            if isinstance(v, bool):
                ok = False
            else:
                try:
                    val = int(v)
                except (TypeError, ValueError):
                    ok = False
                if ok and not (rule[0] <= val <= rule[1]):
                    ok = False
        elif kind == "bool":
            if isinstance(v, bool):
                pass
            elif isinstance(v, (int, str)) and str(v).strip().lower() in TRUE_WORDS + FALSE_WORDS:
                val = str(v).strip().lower() in TRUE_WORDS
            else:
                ok = False
        elif kind == "choice":
            val = str(v).strip().lower()
            ok = val in rule
        elif kind == "text":
            ok = isinstance(v, str) and bool(v.strip())
            val = v.strip() if ok else v
        elif kind == "token":
            val = v.strip() if isinstance(v, str) else ""
            ok = isinstance(v, str) and (val == "" or bool(TOKEN_RE.fullmatch(val)))
        elif kind == "strlist":
            ok = isinstance(v, list) and all(isinstance(x, str) for x in v)
            val = [x.strip() for x in v if x.strip()] if ok else v
            if ok and key == "paired_extensions":
                val = [x for x in (y.lower() for y in val) if EXT_ID_RE.fullmatch(x)]
        else:                                    # "str"
            ok = isinstance(v, str)
        if not ok:
            warns.append(f"config.json 字段 {key}={v!r} 非法，已回退默认 {DEFAULTS[key]!r}")
            val = DEFAULTS[key]
        cfg[key] = val
    if not str(cfg.get("profile") or "").strip():
        cfg["profile"] = "Default"
    return cfg


def load_config():
    cfg = dict(DEFAULTS)
    warns = []
    if CONFIG_PATH.exists():
        try:
            raw = json.loads(CONFIG_PATH.read_text("utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("配置顶层必须是 JSON 对象")
            cfg.update({k: v for k, v in raw.items() if k in DEFAULTS})
        except Exception as e:  # noqa: BLE001
            warns.append(f"config.json 无法解析（{e}），已按默认值运行")
            try:
                bak = CONFIG_PATH.with_name(CONFIG_PATH.name + ".broken")
                if not bak.exists():
                    shutil.copy2(CONFIG_PATH, bak)   # 保留现场，供手动修复
            except Exception:
                pass
    else:
        try:
            CONFIG_PATH.write_text(json.dumps(DEFAULTS, ensure_ascii=False, indent=2), "utf-8")
        except OSError as e:
            warns.append(f"无法写入默认 config.json：{e}")
    validate_config(cfg, warns)
    if warns:
        cfg["_warnings"] = warns
    return cfg


def save_config(cfg):
    """把可持久化的配置写回 config.json（忽略 _ 前缀的运行时字段），原子替换避免写坏。
    使用全局 CONFIG_LOCK 与唯一临时文件名，避免并发写入互相覆盖或留下半成品。"""
    with CONFIG_LOCK:
        data = {k: v for k, v in cfg.items() if not str(k).startswith("_")}
        tmp = CONFIG_PATH.with_name(f"{CONFIG_PATH.name}.{uuid.uuid4().hex[:8]}.tmp")
        try:
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), "utf-8")
            os.replace(tmp, CONFIG_PATH)
            try:                       # 含 access_token/pair_secret，尽量收紧权限（Windows 依赖目录 ACL）
                os.chmod(CONFIG_PATH, 0o600)
            except OSError:
                pass
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass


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


WIN_RESERVED = {"CON", "PRN", "AUX", "NUL",
                *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}


def safe_component(name, limit=90):
    """单级路径安全化：清理非法字符，并给 Windows 保留设备名（CON/NUL/COM1…）加前缀。"""
    s = sanitize(name, limit)
    if s.split(".")[0].strip().upper() in WIN_RESERVED:
        s = "_" + s
    return s or "untitled"


def ensure_access_token(cfg):
    """返回可用的访问令牌；没有则生成并写回 config.json（远程/非回环绑定时自动启用）。"""
    tok = str(cfg.get("access_token") or "").strip()
    if tok:
        return tok
    import secrets
    tok = secrets.token_hex(16)
    cfg["access_token"] = tok
    try:
        save_config(cfg)
    except Exception:  # noqa: BLE001
        pass
    return tok


def _secret_fp(sec):
    """配对码指纹：登记 paired_extensions 时写入，轮换配对码后据此让旧登记失效。"""
    import hashlib
    return hashlib.sha256(str(sec or "").encode("utf-8")).hexdigest()[:16]


def remember_paired_extension(cfg, secret, ext):
    """登记已配对扩展 ID。配对码变化（指纹不符）时先清空旧登记再记新的，旧扩展随之失效。"""
    ext = str(ext or "").strip().lower()
    if not EXT_ID_RE.fullmatch(ext):
        return
    with CONFIG_LOCK:
        fp = _secret_fp(secret)
        changed = False
        if str(cfg.get("paired_secret_fp") or "") != fp:
            cfg["paired_extensions"] = []
            cfg["paired_secret_fp"] = fp
            changed = True
        ids = [str(x) for x in (cfg.get("paired_extensions") or [])]
        if ext not in ids:
            ids.append(ext)
            cfg["paired_extensions"] = ids
            changed = True
        if changed:                      # 启动复核/重复验证不触发无谓写盘
            try:
                save_config(cfg)
            except Exception:  # noqa: BLE001
                pass


def ensure_pair_secret(cfg):
    """扩展配对码：优先复用访问令牌（令牌模式下控制台 URL 已含它）；否则生成独立 pair_secret 并保存。"""
    tok = str(cfg.get("access_token") or "").strip()
    if tok:
        return tok
    sec = str(cfg.get("pair_secret") or "").strip()
    if sec and TOKEN_RE.fullmatch(sec):
        return sec
    import secrets
    sec = secrets.token_hex(16)
    cfg["pair_secret"] = sec
    try:
        save_config(cfg)
    except Exception:  # noqa: BLE001
        pass
    return sec


def _url_host(host):
    """IPv6 字面量在 URL 中需要方括号。"""
    h = str(host or "").strip()
    if ":" in h and not h.startswith("["):
        return f"[{h}]"
    return h


def connect_host(host):
    """把监听通配地址映射为可连接的本机地址：0.0.0.0→127.0.0.1，::→::1（Windows AF_INET6 为 v6-only）。"""
    h = str(host or "127.0.0.1").strip() or "127.0.0.1"
    if h == "0.0.0.0":
        return "127.0.0.1"
    if h == "::":
        return "::1"
    return h


def login_wait_timeout(cfg):
    """任务等待“启动自动登录/独立窗口扫码”完成的最长秒数，跟随 auto_capture_wait。"""
    try:
        w = int(cfg.get("auto_capture_wait") or 150)
    except (TypeError, ValueError):
        w = 150
    return max(30, min(3600, w + 30))


def is_loopback_host(host):
    return str(host or "").strip().strip("[]").lower() in ("127.0.0.1", "localhost", "::1")


def cleanup_task_files(parts_dir, keep, files=()):
    """合并完成后的中间文件清理；keep_parts=true 时保留媒体流与标记文件以便排查/二次合并。"""
    if keep:
        return
    for p in files:
        try:
            Path(p).unlink(missing_ok=True)
        except OSError:
            pass
    parts_dir = Path(parts_dir)
    if parts_dir.exists():
        for p in parts_dir.glob("*"):
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass
        try:
            parts_dir.rmdir()
            parts_dir.parent.rmdir()      # .parts 为空时一并移除
        except OSError:
            pass


def fit_output_path(out, limit=240, base=None):
    """Windows 传统路径上限：base（如输出目录）原样保留不截断；
    仅对 base 内的相对目录段做稳定截断（固定上限，不随标题长度变化），再按剩余空间截文件名段。"""
    out = Path(out)
    parts = list(out.parts)
    base_parts = list(Path(base).parts) if base is not None else None
    if base_parts is not None and len(parts) > len(base_parts) and parts[:len(base_parts)] == base_parts:
        rel_start = len(base_parts)
    else:
        if base_parts is not None:
            base_parts = []
        rel_start = 1 if len(parts) > 1 else 0
    if rel_start >= len(parts):
        if len(str(out)) > limit:
            raise RuntimeError(f"输出路径过长（{len(str(out))} 字符，上限 {limit}），请缩短输出目录或 filename_template")
        return out
    changed = False
    for i in range(rel_start, len(parts) - 1):     # 只截相对目录段（不动 base/盘符）
        if len(parts[i]) > 40:
            parts[i] = parts[i][:40].rstrip(" .") or "dir"
            changed = True
    if changed:
        out = Path(*parts)
    parts = list(out.parts)
    if len(str(out)) > limit:
        idx = len(parts) - 1
        name = parts[idx]
        stem, dot, extn = name.rpartition(".")
        stem_base = stem if dot else name
        ext = ("." + extn) if dot else ""
        fixed = len(str(Path(*parts[:idx]))) + 1 + len(ext)
        avail = limit - fixed
        if avail < 1:                # 输出目录本身已占满上限：文件名再短也无法容纳
            raise RuntimeError(
                f"输出路径过长（{len(str(out))} 字符，上限 {limit}）：输出目录已占 {fixed - 1} 字符，"
                "请缩短输出目录或 filename_template")
        keep = min(len(stem_base), avail)    # 允许文件名主体缩短到 1 字符（保留扩展名），不再强制 12
        parts[idx] = stem_base[:keep] + ext
        out = Path(*parts)
    while len(str(out)) > limit:                   # 相对目录过深：仅在 base 内逐级缩短
        parts = list(out.parts)
        dirs = [(len(parts[i]), i) for i in range(rel_start, len(parts) - 1) if len(parts[i]) > 8]
        if not dirs:
            break
        _, i = max(dirs)
        parts[i] = parts[i][:max(8, len(parts[i]) // 2)].rstrip(" .") or "dir"
        out = Path(*parts)
    if len(str(out)) > limit:
        raise RuntimeError(f"输出路径过长（{len(str(out))} 字符，上限 {limit}），请缩短输出目录或 filename_template")
    return out


def parse_page_selector(spec, total):
    """把分P选择解析为 1 基下标列表。支持 all / 3 / p3 / 第3P / 1-5 / 3- / 1,3,5。

    严格模式：无法识别的 token 或越界页号直接抛 ValueError（不再静默丢弃/截断）。
    """
    raw = (spec or "all").strip()
    low = raw.lower()
    if low in ("", "all", "*", "全部"):
        return list(range(1, total + 1))
    bad = f"分P选择无效：{raw}（该视频共 {total} P，可填 3 / p3 / 1-5 / 1,3,5）"
    picked = set()
    for tok in re.split(r"[,，、;；\s]+", low):
        if not tok:
            continue
        tok = re.sub(r"^(p|第)\s*", "", tok).rstrip("p").strip()
        m = re.fullmatch(r"(\d+)\s*[-~至到]\s*(\d+)?", tok)
        if m:
            a = int(m.group(1))
            b = int(m.group(2)) if m.group(2) else total
            lo, hi = min(a, b), max(a, b)
            if a < 1 or a > total or hi > total:
                raise ValueError(bad)
            picked.update(range(lo, hi + 1))
        elif tok.isdigit():
            n = int(tok)
            if n < 1 or n > total:
                raise ValueError(bad)
            picked.add(n)
        else:
            raise ValueError(bad)
    if not picked:
        raise ValueError(bad)
    return sorted(picked)


BV_RE = re.compile(r"bv([0-9A-Za-z]{10})", re.I)


def norm_bvid(*vals):
    """从 id / webpage_url 等提取规范 BV 号（忽略大小写前缀，去掉 yt-dlp 的 _pN 后缀）。"""
    for v in vals:
        if not v:
            continue
        m = BV_RE.search(str(v))
        if m:
            return "BV" + m.group(1)
    return ""


def url_page(url):
    """取 URL 查询参数中的 ?p=N（1 基页号），无则 0。"""
    try:
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(str(url)).query)
        p = int((q.get("p") or ["0"])[0])
        return p if p > 0 else 0
    except Exception:  # noqa: BLE001
        return 0


def pick_pages(spec, total, default_page=0):
    """分P解析：未传 pages（None/空）且 URL 带 ?p=N 时只选该页；显式“全部/all”表示全选。
    （保持 M-5：CLI/API/右键菜单不传 pages 时尊重 ?p=N；用户显式填写“全部”时按字面全选）"""
    raw = "" if spec is None else str(spec).strip()
    if raw == "":
        if default_page:
            if not (1 <= default_page <= total):
                raise ValueError(f"分P选择无效：{raw or '空'}（该视频共 {total} P，"
                                 f"可填 3 / p3 / 1-5 / 1,3,5）")
            return [default_page]
        return list(range(1, total + 1))
    return parse_page_selector(raw, total)


def is_short_url(url):
    """仅精确匹配 b23.tv / bili2233.cn 域名为短链（不做任意子串匹配，避免 SSRF 误触发）。"""
    try:
        h = (urllib.parse.urlsplit(str(url)).hostname or "").lower()
    except Exception:  # noqa: BLE001
        return False
    return h in ("b23.tv", "bili2233.cn")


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
    url = m.group(0).rstrip("，。、）)]}！？；：》】…」』\"'")
    if is_short_url(url):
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
        self.last_good = None          # 上次校验有效的会话快照（网络失败时沿用；含文件指纹）
        self.auth_failed_fps = set()   # 已被服务端明确判定未登录的 Cookie 文件指纹（防网络失败时复活旧会话）
        self.lock = threading.Lock()

    def _candidates(self):
        """按优先级列出可用的 Cookie 文件：抓取缓存 → 配置的 cookies_file。"""
        out, seen = [], set()
        if self.cache.exists() and self.cache.stat().st_size > 40:
            out.append(("缓存 cookies.txt", self.cache))
            seen.add(str(self.cache.resolve()))
        cf = (self.cfg.get("cookies_file") or "").strip()
        if cf:
            p = Path(cf).expanduser()
            try:
                key = str(p.resolve())
            except OSError:
                key = str(p)
            if p.exists() and key not in seen:
                out.append((f"配置 {p.name}", p))
        return out

    @staticmethod
    def _file_fp(p):
        """Cookie 文件指纹（路径 + 内容 SHA-256）：重写相同内容（如 _from_browser 每次重存）不改变指纹。"""
        try:
            pp = Path(p)
            import hashlib
            return (str(pp.resolve()), hashlib.sha256(pp.read_bytes()).hexdigest()[:32])
        except OSError:
            return None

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

    def _query_nav(self):
        """用当前 self.jar 调 nav 接口，返回 info；self.source 由调用方先设好。"""
        try:
            hdr = {"User-Agent": UA, "Referer": "https://www.bilibili.com/"}
            ck = self.cookie_header()
            if ck:
                hdr["Cookie"] = ck
            req = urllib.request.Request(
                "https://api.bilibili.com/x/web-interface/nav", headers=hdr)
            with urllib.request.urlopen(req, timeout=15) as r:
                data = json.loads(r.read().decode("utf-8", "replace"))
            code = data.get("code")
            msg_txt = str(data.get("message") or "")
            d = data.get("data") or {}
            ok = code == 0 and bool(d.get("isLogin"))
            if not ok:
                # HTTP 200 但业务码/文案为风控限流：按传输错误处理，避免清空有效 Cookie
                if code in (-412, -509, -799, -403) or any(k in msg_txt for k in ("拦截", "频繁", "风控")):
                    return {"ok": False, "checked": True, "uname": "", "vip": False, "level": 0,
                            "transport_error": True,
                            "msg": f"登录检测被风控/限流（{code}）：{msg_txt or '请稍后重试'}",
                            "source": self.source}
            exp = 0
            for c in (self.jar or []):
                if c.name == "SESSDATA" and "bilibili" in (c.domain or ""):
                    exp = int(c.expires or 0)
            return {
                "ok": ok,
                "checked": True,
                "uname": d.get("uname") or "",
                "vip": d.get("vipStatus") == 1,
                "level": (d.get("level_info") or {}).get("current_level") or 0,
                "expire": exp,
                "msg": "已登录" if ok else (
                    "未登录：请点“抓取登录态”或在浏览器登录 bilibili.com 后刷新"
                    if code == 0 else (msg_txt or "登录态无效")),
                "source": self.source,
            }
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "checked": True, "uname": "", "vip": False, "level": 0,
                    "transport_error": True,
                    "msg": f"登录检测失败（网络/风控）：{e}", "source": self.source}

    def refresh(self):
        """按 缓存 → cookies_file → 浏览器直读 逐级校验，采用第一个真正登录有效的来源。

        - 明确认证失败（isLogin=false / code 非风控错误）：清空会话并清掉 last_good，记录该文件指纹已失效；
        - 网络/风控传输错误（异常、HTTP 错误、HTTP200 风控业务码）：
          * 磁盘文件与上次成功一致且未被明确判失效 → 沿用 last_good（ok=True + net_error）；
          * 否则保留本次实际读取到的 Cookie（含浏览器直读 jar）并标记 retained=True（ok=False、_cookies_ok=True），
            不再复活已明确失效的旧会话。
        """
        with self.lock:
            self.err = ""
            attempts = []
            transport = False
            retained_candidates = []  # [(jar,label,file,fp)] 仅遇传输错误的候选，按读取顺序保留（R2-L1）
            auth_failed_now = []     # 本次被服务端明确判定未登录的文件指纹
            for label, p in self._candidates():
                try:
                    jar = self._load_file(p)
                except Exception as e:  # noqa: BLE001
                    attempts.append(f"{label} 读取失败：{e}")
                    continue
                fp = self._file_fp(p)
                self.jar = jar
                self.source = label
                info = self._query_nav()
                if info.get("ok"):
                    self.cfg["_cookiefile"] = str(p)
                    self.cfg["_cookies_ok"] = True
                    self.info = info
                    self.last_good = {"jar": jar, "source": label, "file": str(p),
                                      "fp": fp, "info": dict(info)}
                    if fp:
                        self.auth_failed_fps.discard(fp)
                    return self.info
                if info.get("transport_error"):
                    transport = True
                    retained_candidates.append((jar, label, str(p), fp))
                else:
                    if fp:
                        auth_failed_now.append(fp)
                attempts.append(f"{label}：{info.get('msg')}")
            if (self.cfg.get("browser") or "none").lower() not in ("", "none"):
                try:
                    jar = self._from_browser()
                    fp = self._file_fp(self.cache)
                    self.jar = jar
                    self.source = "浏览器直读"
                    info = self._query_nav()
                    if info.get("ok"):
                        self.cfg["_cookiefile"] = str(self.cache)
                        self.cfg["_cookies_ok"] = True
                        self.info = info
                        self.last_good = {"jar": jar, "source": "浏览器直读",
                                          "file": str(self.cache), "fp": fp, "info": dict(info)}
                        if fp:
                            self.auth_failed_fps.discard(fp)
                        return self.info
                    if info.get("transport_error"):
                        transport = True
                        retained_candidates.append((jar, "浏览器直读", str(self.cache), fp))
                    else:
                        if fp:
                            auth_failed_now.append(fp)
                    attempts.append(f"浏览器直读：{info.get('msg')}")
                except Exception as e:  # noqa: BLE001
                    attempts.append(str(e))
                    self.err = str(e)
            for fp in auth_failed_now:
                self.auth_failed_fps.add(fp)
            if transport:
                # 1) 磁盘文件未变且未被明确判失效 → 沿用上次有效会话
                g = self.last_good
                if g:
                    cur_fp = self._file_fp(g["file"])
                    if cur_fp is not None and cur_fp == g.get("fp") and cur_fp not in self.auth_failed_fps:
                        self.jar = g["jar"]
                        self.source = g["source"]
                        self.cfg["_cookiefile"] = g["file"]
                        self.cfg["_cookies_ok"] = True
                        info = dict(g["info"])
                        info.update({
                            "net_error": True, "transport_error": True, "source": g["source"],
                            "msg": f"{info.get('msg') or '已登录'}（最近一次检测失败：网络/风控，已沿用上次有效登录态）",
                        })
                        self.info = info
                        return self.info
                # 2) 本次实际读到的候选（按顺序取第一个未被明确判失效的）→ 保留供解析，标记检测失败
                picked = next((c for c in retained_candidates
                               if c[3] not in self.auth_failed_fps), None)
                if picked is not None:
                    jar, label, fpath, fp = picked
                    self.jar = jar
                    self.source = label
                    self.cfg["_cookiefile"] = fpath
                    self.cfg["_cookies_ok"] = True
                    self.info = {
                        "ok": False, "checked": True, "uname": "", "vip": False, "level": 0,
                        "net_error": True, "transport_error": True, "retained": True,
                        "msg": ("登录检测失败（网络/风控），已保留本地 Cookie 供解析使用："
                                + "；".join(a for a in attempts if a))[:300],
                        "source": self.source,
                    }
                    return self.info
            # 3) 明确认证失败 / 无可用 Cookie：清空会话并让 last_good 失效（防止后续传输错误复活旧会话）
            if not transport or auth_failed_now:
                self.last_good = None
            self.jar = http.cookiejar.CookieJar()
            self.source = "无"
            self.cfg["_cookies_ok"] = False
            self.cfg["_cookiefile"] = ""
            extra = "（网络/风控，且上次已明确未登录）" if transport else ""
            self.info = {
                "ok": False, "checked": True, "uname": "", "vip": False, "level": 0,
                "net_error": bool(transport), "transport_error": bool(transport),
                "msg": (extra + "；".join(a for a in attempts if a)
                        or ("未检测到登录态：请点“抓取登录态”，或在 config.json 设置 cookies_file" + extra))[:300],
                "source": self.source,
            }
            return self.info


# ------------------------------------------------------------ 解析与选源
# 清晰度档位对应的名义高度：宽银幕/竖屏不应按像素短边误判档位
QN_HEIGHT = {127: 4320, 126: 2160, 125: 2160, 120: 2160, 116: 1080, 112: 1080,
             80: 1080, 74: 720, 64: 720, 32: 480, 16: 360}


def _h(fmt):
    """清晰度高度：优先用 B 站档位对应的名义高度（1920×816 的宽银幕仍是 1080P），
    其次 height 字段，最后才退回短边。"""
    try:
        q = int(fmt.get("quality"))
        if q in QN_HEIGHT:
            return QN_HEIGHT[q]
    except (TypeError, ValueError):
        pass
    h = fmt.get("height")
    if h:
        return int(h)
    return 0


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


def attach_page_suffix(out, page, page_total):
    """多 P 或 URL 指定页（page>1）时在文件名末尾追加 _pNN；仅检查文件名尾部，避免标题含 p3 误判。"""
    out = Path(out)
    need = int(page_total or 1) > 1 or int(page or 1) > 1
    if not need:
        return out
    if re.search(rf"(?<![0-9a-z])p0*{int(page)}(?![0-9])\s*$", out.stem, re.I):
        return out
    # yt-dlp 多 P 标题自带零填充页标记（如 " p03 分P名"）时不再追加，避免文件名出现两次 p03
    if re.search(rf"(?:^|\s)p{int(page):02d}(?=\s)", out.stem):
        return out
    return out.with_name(f"{out.stem}_p{int(page):02d}{out.suffix}")


def quality_tag(vfmt):
    """文件名用质量标签：1080P+ 标“1080P高码率”；HDR/杜比（2160P 档）按实际档位标注。"""
    if not vfmt:
        return "audio"
    qn = _qn(vfmt)
    if qn in (112, 116):
        return "1080P高码率"
    if qn == 125:
        return "2160P-HDR"
    if qn == 126:
        return "2160P-杜比视界"
    if qn == 127:
        return "8K"
    return f"{_h(vfmt)}P"


def make_ydl_opts(cfg, extra=None):
    class _Null:
        def debug(self, m): pass
        def info(self, m): pass
        def warning(self, m): pass
        def error(self, m): pass

    # 不传 prefer_multi_flv：yt-dlp 按列表真值判断并 int(值)，传 ["false"] 反而触发
    # ValueError；默认不传时 yt-dlp 自身会在 mp4 可用时优先 mp4。
    opts = {"quiet": True, "no_warnings": True, "skip_download": True,
            "noprogress": True, "logger": _Null(), "socket_timeout": 20}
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
        # 先保分辨率：高码率档（1080P+/60）优先，其次 _h 降序，再比码率/帧率/AVC
        return sorted(cand, key=lambda f: ((_qn(f) in HIGH_BITRATE_QN),
                                           _h(f),
                                           (f.get("tbr") or 0),
                                           (f.get("fps") or 0),
                                           "avc" in (f.get("vcodec") or "")),
                      reverse=True)[0]
    if preset == "1080p":
        cand = [f for f in formats if _h(f) <= 1080] or formats
        # 分辨率优先，AVC 仅在同分辨率内作为次级偏好
        return sorted(cand, key=lambda f: (_h(f),
                                           "avc" in (f.get("vcodec") or ""),
                                           (f.get("tbr") or 0)), reverse=True)[0]
    if preset == "720p":
        cand = [f for f in formats if _h(f) <= 720] or formats
        return sorted(cand, key=lambda f: (_h(f), (f.get("tbr") or 0)), reverse=True)[0]
    return sorted(formats, key=lambda f: (f.get("tbr") or 0), reverse=True)[0]


def pick_audio(formats):
    """优先真正 AAC（acodec 含 mp4a）；ext=m4a 的 EC-3(杜比) 不当作 AAC。
    无 AAC 时回退：非 EC-3 普通音轨 → 其余（EC-3/FLAC 等）按码率最高。"""
    if not formats:
        return None
    def _tbr(f):
        return f.get("tbr") or 0
    aac = [f for f in formats if "mp4a" in str(f.get("acodec") or "").lower()]
    if aac:
        return max(aac, key=_tbr)
    plain = [f for f in formats if not any(k in str(f.get("acodec") or "").lower()
                                          for k in ("ec-3", "eac3", "ac-3"))]
    pool = plain or formats
    return max(pool, key=_tbr)


def explain(info, vfmt, preset, login):
    """给出“为什么是这一档”的明确原因，供 UI 与日志展示。"""
    notes = []
    fmts = video_formats(info)
    auds = audio_formats(info)
    if preset == "audio":
        a = pick_audio(auds)
        return ["仅下载音频：" + ((a or {}).get("acodec") or "未知")]
    if not fmts:
        if auds:
            a = pick_audio(auds)
            return ["该稿件未提供视频流，已按仅音频保存：" + ((a or {}).get("acodec") or "未知")]
        return ["该视频没有可用的媒体流（可能是付费/地区限制/已失效）"]
    h = _h(vfmt)
    qn = _qn(vfmt)
    tbr = int(vfmt.get("tbr") or 0)
    if not (login.get("ok") or login.get("retained")) and h < 1080 and preset != "audio":
        notes.append("未检测到登录态，高清晰度受限；建议先抓取登录态再下载")
    if preset in ("1080p_high", "1080p", "720p"):
        need = {"1080p_high": 1080, "1080p": 1080, "720p": 720}[preset]
        if h < need:
            avail = sorted({_h(f) for f in fmts if _h(f)}, reverse=True)
            if not (login.get("ok") or login.get("retained")):
                why = "未登录"
            elif need not in avail:
                have = "/".join(f"{x}P" for x in avail) or f"{h}P"
                why = f"该视频未提供 {need}P 档（可选档位：{have}）"
            else:
                why = "清晰度策略未选中该档（请检查格式排序）"
            notes.append(f"无法达到 {need}P，已回退到可用的最高 {h}P（原因：{why}）")
        if preset == "1080p_high" and h == 1080:
            has_high = any(_h(f) == 1080 and _qn(f) in HIGH_BITRATE_QN for f in fmts)
            if not has_high:
                notes.append("该视频未提供 1080P 高码率(1080P+/60帧) 源，已使用 1080P 最高可用码率")
            elif qn not in HIGH_BITRATE_QN:
                if not (login.get("vip") or login.get("retained")):
                    notes.append("1080P 高码率(1080P+/60帧) 为大会员专享，当前账号非大会员，"
                                 f"已回退到 1080P {tbr}kbps")
                else:
                    notes.append(f"高码率源取流失败或不可用，已回退到 1080P {tbr}kbps")
    if preset == "auto":
        notes.append(f"最高画质优先：已选中可用最高档 {QN_NAMES.get(qn, f'{h}P')} · {tbr}kbps"
                     + ("（大会员档）" if qn in VIP_QN else ""))
    if qn in VIP_QN and not login.get("vip") and not login.get("retained"):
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


# B 站 DASH 取流 URL 带 deadline/upsig/trid 等时效签名参数，重解析会变；
# 流身份应按“稳定的媒体路径 + 非签名参数”计算，签名仅作本次传输地址。
VOLATILE_QUERY_KEYS = {
    "deadline", "upsig", "uparams", "trid", "uipk", "nbs", "gen", "os", "oi",
    "mid", "platform", "bvc", "buvid", "e", "gd", "tiv", "f", "sign", "ts",
    "token", "auth_key", "drm_type", "bstar", "p2p_type", "orderid", "agrr",
}


def _url_key(url):
    """稳定的媒体流指纹：剥离签名/时效参数，仅保留路径与稳定查询项。"""
    import hashlib
    try:
        u = urllib.parse.urlsplit(str(url))
        q = urllib.parse.parse_qsl(u.query, keep_blank_values=True)
        stable = sorted((k, v) for k, v in q if k.lower() not in VOLATILE_QUERY_KEYS)
        raw = u.path + "?" + urllib.parse.urlencode(stable)
    except Exception:  # noqa: BLE001
        raw = str(url)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def _done_marker(path):
    return path.with_suffix(path.suffix + ".done")


def _stream_complete(path, url, total=None):
    """已有完成标记且 URL 指纹/大小一致 → 认为该流已下载完成，可直接跳过重下。"""
    mk = _done_marker(path)
    if not (path.exists() and mk.exists()):
        return False
    try:
        m = json.loads(mk.read_text("utf-8"))
        size = path.stat().st_size
    except Exception:
        return False
    if m.get("url") != _url_key(url) or m.get("size") != size or size <= 0:
        return False
    return total is None or total == size


def _mark_done(path, url, size):
    try:
        _done_marker(path).write_text(
            json.dumps({"url": _url_key(url), "size": int(size), "at": time.time()}), "utf-8")
    except Exception:
        pass


def download_stream(url, headers, path, connections, meter, stop, retries=3):
    """分片多连接下载单个流；支持断点续传（.state）与已完成流识别（.done 标记）。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    state_path = path.with_suffix(path.suffix + ".state")
    # 视频已完成但音频/合并失败时，重试直接复用已完成文件，不重下
    if _stream_complete(path, url):
        meter.add(path.stat().st_size)
        return
    total, ranged = _probe(url, headers)
    if _stream_complete(path, url, total):
        meter.add(path.stat().st_size)
        return

    if not total or not ranged or connections <= 1:
        _single_stream(url, headers, path, meter, stop, retries)
        _mark_done(path, url, path.stat().st_size)
        return

    key = _url_key(url)
    seg = max(2 << 20, total // max(1, connections * 6))
    nseg = max(1, math.ceil(total / seg))
    if nseg > 512:
        nseg = 512
        seg = math.ceil(total / nseg)

    done = set()
    if path.exists() and path.stat().st_size == total and state_path.exists():
        try:
            st = json.loads(state_path.read_text("utf-8"))
            # 源、总长、分片参数都一致才复用旧进度，防媒体源变化后拼接错误
            if (st.get("total") == total and st.get("url") == key
                    and int(st.get("seg") or 0) == seg):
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
            state_path.write_text(json.dumps({
                "total": total, "seg": seg, "url": key, "done": sorted(done)}), "utf-8")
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
            counted = [0]          # 本分片已计入 Meter 的字节；重试归零后靠差值回滚，不虚增

            def on_part(n, counted=counted, start=start, end=end):
                n = min(n, end - start + 1)
                delta = n - counted[0]
                if delta:
                    counted[0] = n
                    meter.add(delta)

            try:
                _fetch(url, headers, start, end, path, retries, stop, on_part)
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
    _mark_done(path, url, total)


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
                sent = 0                      # 本次尝试内已写入的绝对字节（供上层做差值统计）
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
                        sent += len(buf)
                        on_bytes(sent)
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
    """无 Range 分片时的单连接下载：写入 .part 与 .part.meta（绑定稳定媒体指纹）；
    重试或下次任务可凭文件长度用 Range 续传；源不匹配的残片丢弃；服务器忽略 Range
    （返回 200）时从头重写并回滚已计入的进度。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_name(path.name + ".part")
    meta_path = path.with_name(path.name + ".part.meta")
    key = _url_key(url)
    counted = 0                      # 本次调用计入 Meter 的字节

    def read_meta():
        try:
            m = json.loads(meta_path.read_text("utf-8"))
            return m if isinstance(m, dict) else {}
        except Exception:  # noqa: BLE001
            return {}

    def drop_part():
        for p in (part, meta_path):
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass

    if part.exists() and part.stat().st_size > 0:
        if read_meta().get("url") == key:
            have = part.stat().st_size
            meter.add(have)          # 上次遗留的部分计入进度
            counted += have
        else:
            drop_part()              # 不同媒体源（重解析后换流/换登录态）：旧残片不可复用
    if not part.exists():
        try:
            meta_path.write_text(json.dumps({"url": key}), "utf-8")
        except OSError:
            pass

    last = None
    for attempt in range(retries + 1):
        if stop.is_set():
            raise Cancelled()
        try:                              # 确保 .part 始终有配套指纹 meta（416 丢残片后重试可继续续传）
            if not meta_path.exists() or read_meta().get("url") != key:
                meta_path.write_text(json.dumps({"url": key}), "utf-8")
        except OSError:
            pass
        have = part.stat().st_size if part.exists() else 0
        try:
            h = dict(headers)
            if have > 0:
                h["Range"] = f"bytes={have}-"
            req = urllib.request.Request(url, headers=h)
            try:
                resp = urllib.request.urlopen(req, timeout=30)
            except urllib.error.HTTPError as e:
                # 416 只在 Content-Range 能证明“已写到末尾”时才认可完成；否则丢弃残片重下
                if e.code == 416 and have > 0:
                    total = None
                    m = re.search(r"/(\d+)\s*$", e.headers.get("Content-Range") or "")
                    if m:
                        total = int(m.group(1))
                    if total is not None and total == have:
                        os.replace(part, path)
                        meta_path.unlink(missing_ok=True)
                        return
                    if counted:
                        meter.add(-counted)
                        counted = 0
                    drop_part()
                    try:                      # 丢弃残片后立即重建 meta，避免下次重试误丢进度
                        meta_path.write_text(json.dumps({"url": key}), "utf-8")
                    except OSError:
                        pass
                raise
            with resp as r:
                status = getattr(r, "status", None) or r.getcode()
                if status not in (200, 206):
                    raise IOError(f"单流下载返回 HTTP {status}")
                expected = None
                if status == 206:
                    cr = r.headers.get("Content-Range") or ""
                    m2 = re.search(r"/(\d+)\s*$", cr)
                    if m2:
                        expected = int(m2.group(1))
                    mstart = re.match(r"bytes\s+(\d+)-", cr)
                    if mstart and have > 0 and int(mstart.group(1)) != have:
                        raise IOError("服务器返回的续传起点与本地残片不一致")
                else:
                    cl = str(r.headers.get("Content-Length") or "")
                    if cl.isdigit():
                        expected = int(cl)
                if have > 0 and status == 200:      # 服务器忽略 Range → 从头重写
                    if counted:
                        meter.add(-counted)
                    counted = 0
                mode = "ab" if status == 206 else "wb"
                with open(part, mode) as f:
                    while True:
                        if stop.is_set():
                            raise Cancelled()
                        buf = r.read(1 << 18)
                        if not buf:
                            break
                        f.write(buf)
                        counted += len(buf)
                        meter.add(len(buf))
            size_now = part.stat().st_size if part.exists() else 0
            if expected is not None and size_now < expected:
                raise IOError(f"下载未完成（{size_now}/{expected}），将续传")
            os.replace(part, path)
            meta_path.unlink(missing_ok=True)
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
    p = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                         creationflags=CREATE_NO_WINDOW)
    err_chunks = deque(maxlen=32)          # 只保留最后 ~128KB，防管道写满死锁

    def _drain():
        try:
            while True:
                chunk = p.stderr.read(4096)
                if not chunk:
                    break
                err_chunks.append(chunk)
        except Exception:  # noqa: BLE001
            pass

    reader = threading.Thread(target=_drain, daemon=True)
    reader.start()
    try:
        while p.poll() is None:
            if stop.is_set():
                try:
                    p.kill()
                    p.wait(timeout=5)
                except Exception:  # noqa: BLE001
                    pass
                raise Cancelled()
            time.sleep(0.2)
    finally:
        reader.join(timeout=2)
        try:
            if p.stderr:
                p.stderr.close()
        except Exception:  # noqa: BLE001
            pass
        if p.poll() is None:
            try:
                p.kill()
                p.wait(timeout=5)
            except Exception:  # noqa: BLE001
                pass
    if p.returncode != 0:
        err = b"".join(err_chunks).decode("utf-8", "replace").strip()
        raise RuntimeError("ffmpeg 合并失败：" + (err[-400:] or f"code {p.returncode}"))


# ------------------------------------------------------------------ 引擎
class Engine:
    def __init__(self, cfg, session, clean=True, shared=False):
        self.cfg = cfg
        self.session = session
        self.tasks = {}
        self.order = []
        self.lock = threading.RLock()
        self.cv = threading.Condition(self.lock)
        self.stops = {}
        self.logs = deque(maxlen=300)
        self.enqueue_lock = threading.Lock()   # 串行化入队 / 切换目录，避免去重竞态与目录竞态
        self.out_dir = Path(cfg["output_dir"])
        if not self.out_dir.is_absolute():
            self.out_dir = (ROOT / self.out_dir).resolve()
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self.parts_dir = self.out_dir / ".parts"
        self.instance_id = uuid.uuid4().hex[:8]     # 实例级半成品目录：不同实例互不清理对方 .parts
        self.instance_dir = self.parts_dir / f"inst-{self.instance_id}"
        self.workers = []
        self._started = False
        self.capture_lock = threading.Lock()
        self.capturing = ""       # 正在进行的抓取模式，供界面显示
        self.login_ready = threading.Event()   # 服务启动自动登录检测/抓取完成后置位
        self.shared = bool(shared)             # 检测到其它实例共享输出目录时禁用全局清理，避免误删他人半成品
        if clean and not self.shared:
            self._cleanup_legacy_parts()  # 旧版直接放在 .parts/<taskID> 的无主目录
            self.purge_cache()    # 仅清理本实例目录（R2-L7）；不触碰其它实例的 inst-* 目录
        try:
            cfg["filename_template"].format(
                uploader="x", date="20260101", bvid="BV1xxxxxxxxxx", title="x",
                quality="1080P", height=1080, tbr=1000, page=1)
        except (KeyError, IndexError, ValueError) as e:
            self.log(f"filename_template 占位符无效（{e}），任务将回退默认模板", "warn")
        if cfg.get("_warnings"):
            for w in cfg["_warnings"]:
                self.log(f"配置提示：{w}", "warn")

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

    def enqueue(self, text, preset=None, format_id=None, pages=None):
        # 不阻塞入队：登录态若仍在自动抓取，任务会在 _run 启动前等待（见 login_wait_timeout）；
        # 网络解析放在 enqueue_lock 之外，避免长时间阻塞目录切换/重试/其它入队（L-5）
        preset = preset or self.cfg["quality"]
        url, entries = self._resolve_entries(text, preset, pages)
        with self.enqueue_lock:
            return self._create_tasks(url, entries, preset, format_id)

    def _find_duplicate(self, url, preset, page, format_id):
        """队列内同样的“链接+画质策略+分P+手动格式”才算重复（并发下需在锁内调用）。"""
        return next((t for t in self.tasks.values()
                     if t["url"] == url and t["preset"] == preset
                     and t.get("page", 1) == page
                     and t.get("format_id") == format_id
                     and t["status"] in ("queued", "running", "retrying")), None)

    def _resolve_entries(self, text, preset, pages):
        """解析与条目展开（网络请求，不持有 enqueue_lock）。"""
        url = normalize_input(text)
        info = resolve(self.cfg, url)
        entries = []
        if info.get("_type") == "playlist" or info.get("entries"):
            es = [e for e in (info.get("entries") or []) if e]
            es = es[: int(self.cfg["max_playlist_items"])]
            default_page = url_page(url) or url_page(info.get("webpage_url") or "")
            want = pick_pages(pages, len(es), default_page)      # 未传 pages 时尊重 URL ?p=N；显式 全部=全选
            if not want:
                raise ValueError(f"分P选择无效：{pages}（该视频共 {len(es)} P，"
                                 f"可填 3 / p3 / 1-5 / 1,3,5）")
            sel = [(i, es[i - 1]) for i in want]
            for i, e in sel:
                entries.append({"url": e.get("webpage_url") or e.get("url"),
                                "title": e.get("title") or "",
                                "bvid": norm_bvid(e.get("id"), e.get("webpage_url"), e.get("url")),
                                "page": i, "total": len(es)})
        else:
            pg = url_page(url) or 1
            entries.append({"url": info.get("webpage_url") or url,
                            "title": info.get("title") or "",
                            "bvid": norm_bvid(info.get("id"), info.get("webpage_url"), url),
                            "page": pg, "total": 1 if pg <= 1 else pg})
        if not entries:
            raise ValueError("未解析到任何视频条目")
        return url, entries

    def _create_tasks(self, url, entries, preset, format_id):
        created = []
        for e in entries:
            tid = uuid.uuid4().hex[:12]         # 12 位十六进制，避免可枚举的任务 id
            task = {
                "id": tid, "url": e["url"], "bvid": e["bvid"], "title": e["title"] or "(解析中)",
                "page": e.get("page") or 1, "page_total": e.get("total") or 1,
                "uploader": "", "cover": "", "duration": 0, "preset": preset,
                "format_id": format_id, "status": "queued", "phase": "排队中",
                "downloaded": 0, "total": None, "percent": None, "speed": 0,
                "eta": None, "file": "", "quality": "", "notes": [], "error": "",
                "attempts": 0, "created": time.time(), "finished": None,
            }
            with self.lock:
                dup = self._find_duplicate(e["url"], preset, task["page"], format_id)
                if dup:
                    created.append({"id": dup["id"], "dup": True, "title": dup["title"]})
                    continue
                self.tasks[tid] = task
                self.order.append(tid)
                self.cv.notify()
            created.append({"id": tid, "dup": False, "title": task["title"]})
        self.log(f"入队 {len([c for c in created if not c['dup']])} 个任务：{url}", "ok")
        return created

    def _enqueue(self, text, preset=None, format_id=None, pages=None):
        """兼容旧调用：串行解析+创建（enqueue() 已将网络解析移出锁外）。"""
        preset = preset or self.cfg["quality"]
        url, entries = self._resolve_entries(text, preset, pages)
        with self.enqueue_lock:
            return self._create_tasks(url, entries, preset, format_id)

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
                t["phase"] = "正在取消…"
                return True
            else:
                return False
        if purge:            # 未开工的任务：立即回收可能存在的旧半成品
            self._drop_parts(tid)
        return True

    def retry(self, tid):
        with self.enqueue_lock:          # 与切换输出目录/入队互斥，避免目录切换途中任务被重新启动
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
        """删除单个任务的半成品（取消时调用；keep_parts 开启则不动）。"""
        with self.lock:
            t = self.tasks.get(tid)
            if t and t.get("status") in ("queued", "running", "retrying"):
                return 0          # 任务已重新启动（重试/新入队），不删新一轮的半成品
        if not self.cfg.get("cancel_purge_parts", True) or self.cfg.get("keep_parts"):
            return 0
        freed = 0
        d = self.instance_dir / tid
        if d.exists():
            freed += self._dir_size(d)
            shutil.rmtree(d, ignore_errors=True)
        for p in self.out_dir.rglob(f"*.{tid}.merging.*"):
            try:
                freed += p.stat().st_size
                p.unlink()
            except OSError:
                pass
        for dd in (self.instance_dir, self.parts_dir):
            try:
                dd.rmdir()
            except OSError:
                pass
        if freed:
            self.log(f"已删除取消任务的半成品：释放 {human(freed)}", "warn")
        return freed

    def _cleanup_legacy_parts(self):
        """旧版本遗留的 .parts/<taskID> 直接目录（无主）启动时清理；实例目录 inst-* 不动。"""
        if not self.parts_dir.exists():
            return
        for d in list(self.parts_dir.iterdir()):
            if d.name.startswith("inst-"):
                continue
            try:
                if d.is_dir():
                    shutil.rmtree(d, ignore_errors=True)
                else:
                    d.unlink(missing_ok=True)
            except OSError:
                pass
        try:
            self.parts_dir.rmdir()
        except OSError:
            pass

    def purge_cache(self):
        """删除已取消/失败/已完成任务的半成品与合并残留，保留进行中任务。"""
        if getattr(self, "shared", False):
            self.log("检测到可能存在其它实例共享输出目录，跳过全局缓存清理（避免误删其它实例半成品）", "warn")
            return 0
        with self.lock:
            active = {tid for tid, t in self.tasks.items()
                      if t["status"] in ("queued", "running", "retrying")}
        freed = removed = 0
        # R2-L7：只清理本实例目录（.parts/inst-<id>），不触碰同输出目录的其它实例半成品
        if self.instance_dir.exists():
            for d in list(self.instance_dir.iterdir()):
                if d.is_dir() and d.name in active:
                    continue
                freed += self._dir_size(d)
                if d.is_dir():
                    shutil.rmtree(d, ignore_errors=True)
                else:
                    d.unlink(missing_ok=True)
                removed += 1
            for dd in (self.instance_dir, self.parts_dir):
                try:
                    dd.rmdir()
                except OSError:
                    pass
        for p in self.out_dir.rglob("*.merging.*"):   # ffmpeg 中断留下的临时文件
            if any(f".{tid}.merging." in p.name for tid in active):
                continue          # 正在合并的任务不要动（例如临时文件在其它盘/其它系统）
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
                    canceled = stop.is_set()
                    if canceled:
                        task.update(status="canceled", phase="已取消", speed=0, eta=None,
                                    finished=time.time())
                    else:
                        task["attempts"] += 1
                        enough = task["attempts"] > int(self.cfg["retries"])
                        task["error"] = str(e)[:300]
                        task["speed"] = 0
                        task["eta"] = None
                        if enough:
                            task.update(status="failed", phase="失败", finished=time.time())
                if canceled:
                    self.log(f"已取消：{task['title']}", "warn")
                    self._drop_parts(tid)
                    continue
                if task["status"] == "failed":
                    self.log(f"失败：{task['title']} — {task['error']}", "err")
                    continue
                wait = min(20, 3 * task["attempts"])
                self.log(f"重试 {task['attempts']}/{self.cfg['retries']}："
                         f"{task['title']}（{wait}s 后）— {e}", "warn")
                # 用 retrying 而不是 queued：退避期间不被工作线程重新摘走
                with self.lock:
                    if stop.is_set() or task["status"] != "running":
                        task.update(status="canceled", phase="已取消", speed=0, eta=None,
                                    finished=time.time())
                        go_on = False
                    else:
                        task.update(status="retrying", phase=f"等待重试({wait}s)")
                        go_on = True
                if not go_on:
                    self.log(f"已取消：{task['title']}", "warn")
                    self._drop_parts(tid)
                    continue
                deadline = time.time() + wait
                while time.time() < deadline:
                    if stop.is_set():
                        break
                    time.sleep(0.2)
                canceled = False
                with self.lock:
                    if task["status"] == "retrying":
                        if stop.is_set():
                            task.update(status="canceled", phase="已取消", finished=time.time())
                            canceled = True
                        else:
                            task.update(status="queued", phase="排队中")
                            self.cv.notify()
                    elif task["status"] == "canceled":
                        canceled = True
                if canceled:
                    self.log(f"已取消：{task['title']}", "warn")
                    self._drop_parts(tid)

    def _run(self, task, stop):
        cfg = self.cfg
        preset = task["preset"]
        if not self.login_ready.is_set():
            wait_s = login_wait_timeout(cfg)
            with self.lock:
                task["phase"] = "等待登录态…"
            self.log(f"{task['title']}：等待登录态就绪（最多 {wait_s}s）…", "warn")
            deadline = time.time() + wait_s
            while not self.login_ready.is_set():
                if stop.is_set():
                    raise Cancelled()
                left = deadline - time.time()
                if left <= 0:
                    break
                self.login_ready.wait(timeout=min(0.25, left))   # 短轮询，可被取消立刻打断
            if stop.is_set():
                raise Cancelled()
            if not self.login_ready.is_set():
                self.log(f"{task['title']}：登录态仍未就绪，按当前可用状态继续（可能为游客档）", "warn")
        if stop.is_set():
            raise Cancelled()
        info = resolve(cfg, task["url"])
        if stop.is_set():
            raise Cancelled()
        if info.get("_type") == "playlist" and info.get("entries"):
            info = [e for e in info["entries"] if e][0]
        with self.lock:
            task["title"] = info.get("title") or task["title"]
            task["uploader"] = info.get("uploader") or info.get("channel") or ""
            task["bvid"] = norm_bvid(info.get("id"), info.get("webpage_url"), task.get("bvid")) or task["bvid"]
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
            if not afmt:
                raise RuntimeError("该视频没有音频流，无法按仅音频下载")
        else:
            if task.get("format_id"):
                vfmt = next((f for f in fmts if str(f.get("format_id")) == str(task["format_id"])), None)
            else:
                vfmt = None
            if vfmt is None:
                vfmt = pick(fmts, preset)
            afmt = pick_audio(auds)
            if vfmt is None:
                # 没有视频流（纯音频稿件）：降级为仅音频保存，避免后续按视频合并
                if not afmt:
                    raise RuntimeError("该视频没有可用的媒体流（付费/地区限制/已失效）")
                preset = "audio"

        notes = explain(info, vfmt or (fmts[0] if fmts else {"height": 0}), preset, login)
        with self.lock:
            task["notes"] = notes
            task["quality"] = _label(vfmt) if vfmt else (
                "仅音频 " + (afmt.get("acodec") or "m4a") if afmt else "-")
        if vfmt and (_qn(vfmt) in VIP_QN) and not login.get("vip") and not login.get("retained"):
            self.log(f"{task['title']}：所选为大会员画质，账号非会员，可能被降级", "warn")

        # 目标路径
        date = (info.get("upload_date") or time.strftime("%Y%m%d"))
        qtag = quality_tag(vfmt)
        page = int(task.get("page") or 1)
        fmt_args = dict(
            uploader=sanitize(task["uploader"] or "未知UP主", 40),
            date=date, bvid=task["bvid"] or "unknown",
            title=sanitize(task["title"], 80), quality=qtag,
            height=_h(vfmt) if vfmt else 0,
            tbr=int((vfmt or {}).get("tbr") or 0),
            page=page,
        )
        try:
            rel = cfg["filename_template"].format(**fmt_args)
        except (KeyError, IndexError, ValueError) as e:
            self.log(f"filename_template 无效（{e}），已回退默认模板", "warn")
            rel = DEFAULTS["filename_template"].format(**fmt_args)
        ext = "m4a" if preset == "audio" else "mp4"
        out = self.out_dir.joinpath(*[safe_component(s, 90) for s in rel.split("/")])
        out = out.with_name(out.name + "." + ext)
        out = attach_page_suffix(out, page, task.get("page_total"))
        out = fit_output_path(out, base=self.out_dir)
        with self.lock:
            task["file"] = str(out)

        if stop.is_set():
            raise Cancelled()
        if cfg["skip_existing"] and out.exists() and out.stat().st_size > 1024:
            with self.lock:
                task.update(status="done", phase="已存在，跳过", percent=100,
                            file=str(out), finished=time.time(),
                            notes=notes + ["目标文件已存在，跳过下载"])
            self.log(f"跳过已存在：{out.name}", "ok")
            return

        out.parent.mkdir(parents=True, exist_ok=True)
        parts = self.instance_dir / task["id"]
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
        if stop.is_set():                 # 合并完成但尚未落盘：取消仍可阻止成品出现
            raise Cancelled()
        os.replace(tmp_out, out)
        cleanup_task_files(parts, cfg["keep_parts"], (vpath, apath))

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
            ok_s = bool(s.get("ok") or s.get("retained"))
            if s.get("retained"):
                state_txt = "检测失败（网络/风控）但已保留本地 Cookie"
            elif s.get("ok"):
                state_txt = "已登录 " + str(s.get("uname") or "")
            else:
                state_txt = "但检测未登录"
            self.log(f"登录态已就绪：{meta['count']} 条 Cookie，{state_txt}",
                     "ok" if ok_s else "warn")
            return {"ok": ok_s, "login": s, "meta": meta, "retained": bool(s.get("retained"))}
        except Exception as e:  # noqa: BLE001
            self.log(f"抓取失败：{e}", "err")
            return {"ok": False, "error": str(e),
                     "login": self.session.refresh() if self.session.jar else None}
        finally:
            self.capturing = ""
            self.capture_lock.release()
            self.login_ready.set()      # 抓取完成后允许等待中的入队/任务继续

    def auto_login(self):
        """启动时自动做一次登录态检测；无效则自动抓一次（复用 → 独立窗口）。"""
        try:
            self.login_ready.clear()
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
        finally:
            self.login_ready.set()

    def set_output_dir(self, path):
        """手动切换素材目录：校验 → 建目录 → 写权限探测 → 落盘配置。"""
        raw = os.path.expandvars(str(path or "").strip().strip('"').strip("'"))
        if not raw:
            raise ValueError("目录路径不能为空")
        p = Path(raw).expanduser()
        if not p.is_absolute():
            p = (ROOT / p).resolve()
        # 与入队互斥：避免“检查无任务 → 新任务入队 → 切换目录”导致半成品跨目录
        with self.enqueue_lock:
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
            self.instance_dir = self.parts_dir / f"inst-{self.instance_id}"
            self.cfg["output_dir"] = str(p)
            save_config(self.cfg)
        self.log(f"输出目录已切换为：{p}", "ok")
        return str(p)

    def _browse_roots(self):
        cands = []
        try:
            cands.append(Path.home())
        except Exception:  # noqa: BLE001
            pass
        cands.extend([self.out_dir, ROOT])
        for extra in (self.cfg.get("browse_roots") or []):
            try:
                cands.append(Path(str(extra)).expanduser())
            except Exception:  # noqa: BLE001
                pass
        roots = []
        for c in cands:
            try:
                roots.append(c.resolve())
            except OSError:
                pass
        return roots

    @staticmethod
    def _is_drive_root(p):
        t = str(p)
        return bool(re.fullmatch(r"[A-Za-z]:[\\/]?", t)) or t in ("/", "\\")

    def _browse_allowed(self, base):
        """目录浏览白名单：盘符根 + 用户目录 / 输出目录 / 工具目录 / config.browse_roots 及其子目录。"""
        if self._is_drive_root(base):
            return True
        try:
            rb = base.resolve()
        except OSError:
            return False
        for root in self._browse_roots():
            try:
                rb.relative_to(root)
                return True
            except ValueError:
                continue
        return False

    def list_dirs(self, path=""):
        """目录浏览：空路径返回盘符列表，否则返回该目录的子目录（仅限白名单根目录内）。"""
        import string
        raw = os.path.expandvars(str(path or "").strip().strip('"'))
        if not raw:
            drives = [f"{d}:\\" for d in string.ascii_uppercase
                      if Path(f"{d}:\\").exists()]
            return {"path": "", "parent": "", "drives": True, "dirs": drives}
        base = Path(raw).expanduser()
        if not base.exists() or not base.is_dir():
            raise RuntimeError(f"目录不存在：{base}")
        if not self._browse_allowed(base):
            raise RuntimeError(
                "目录浏览受限：仅可浏览 用户目录 / 输出目录 / 工具目录 / browse_roots 及其子目录；"
                "其它位置可在「输出目录」输入框直接填写路径后保存")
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
        ok_s = bool(s.get("ok") or s.get("retained"))
        if s.get("retained"):
            state_txt = "检测失败（网络/风控）但已保留本地 Cookie"
        elif s.get("ok"):
            state_txt = "已登录 " + str(s.get("uname") or "")
        else:
            state_txt = "但校验未登录"
        self.log(f"已从浏览器扩展导入登录态：{len(norm)} 条 Cookie，{state_txt}",
                 "ok" if ok_s else "warn")
        return {"ok": ok_s, "login": s, "count": len(norm), "retained": bool(s.get("retained"))}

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
                "login_ready": self.login_ready.is_set(),
                "tasks": tasks,
                "logs": list(self.logs)[-120:],
                "config": {k: self.cfg[k] for k in
                           ("browser", "profile", "workers", "connections", "retries",
                            "quality", "output_dir", "skip_existing", "keep_parts",
                            "auto_capture", "auto_capture_wait", "cancel_purge_parts")},
                "output_dir": str(self.out_dir),
                "ffmpeg": bool(ffmpeg_exe()),
            }

    def probe(self, text, preset=None):
        preset = preset or self.cfg["quality"]
        url = normalize_input(text)
        info = resolve(self.cfg, url)
        cur = 0
        m = re.search(r"[?&]p=(\d+)", url)
        if m:
            cur = int(m.group(1))
        entries = None
        if info.get("_type") == "playlist" and info.get("entries"):
            _es = [e for e in info["entries"] if e][: int(self.cfg["max_playlist_items"])]
            entries = [{"index": i, "title": e.get("title"),
                        "bvid": norm_bvid(e.get("id"), e.get("webpage_url"), e.get("url")),
                        "url": e.get("webpage_url") or e.get("url"),
                        "duration": e.get("duration") or 0}
                       for i, e in enumerate(_es, 1)]
            # 展示/选项按当前页（?p=N）对应的分 P 取，而不是永远第一 P
            info = _es[cur - 1] if 1 <= cur <= len(_es) else _es[0]
        fmts = video_formats(info)
        auds = audio_formats(info)
        opts = []
        for f in fmts:
            opts.append({"format_id": str(f.get("format_id")), "label": _label(f),
                         "height": _h(f), "tbr": int(f.get("tbr") or 0),
                         "size": f.get("filesize") or f.get("filesize_approx"),
                         "high": _qn(f) in VIP_QN})
        a_best = pick_audio(auds)
        if auds:
            aopt = a_best or auds[0]
            opts.append({"format_id": str(aopt.get("format_id")),
                         "label": "仅音频 · " + (aopt.get("acodec") or "m4a") +
                                  f" · {int(aopt.get('tbr') or 0)}kbps",
                         "height": 0, "tbr": int(aopt.get("tbr") or 0),
                         "size": aopt.get("filesize") or aopt.get("filesize_approx"),
                         "high": False, "audio_only": True})
        # M-8：preset=audio 或纯音频稿件时默认高亮“仅音频”选项，并与实际 pick_audio 一致
        if preset == "audio" or (not fmts and auds):
            default = a_best
        else:
            default = pick(fmts, preset)
        notes = explain(info, default, preset, self.session.info)
        if not self.login_ready.is_set():
            notes = list(notes) + ["登录态正在初始化/抓取中，当前选项可能为游客档；完成后再解析一次"]
        return {
            "url": info.get("webpage_url") or url,
            "title": info.get("title"), "uploader": info.get("uploader"),
            "bvid": norm_bvid(info.get("id"), info.get("webpage_url"), url),
            "duration": info.get("duration") or 0,
            "cover": info.get("thumbnail") or "",
            "options": opts,
            "default_format": str(default.get("format_id")) if default else "",
            "notes": notes,
            "preset": preset,
            "playlist": entries,
            "current_page": cur,
            "login": self.session.info,
            "login_ready": self.login_ready.is_set(),
        }


# --------------------------------------------------------------- HTTP 服务
_PAIR_NONCE_LOCK = threading.Lock()
_PAIR_NONCES = {}          # 已用过的 X-BF-Pair nonce -> 过期时间（120s 窗口内防重放）


class Handler(BaseHTTPRequestHandler):
    engine: Engine = None
    server_version = "BiliFetch/1.0.0"
    MAX_BODY = 1 << 20          # 请求体上限 1 MiB
    timeout = 60                # 单连接空闲/慢读写超时，避免慢连接长期占用线程
    # 访问控制：默认本机回环模式（Host 回环 + Origin 白名单 + 拒绝跨站）；
    # host 非回环或显式配置 access_token 时启用访问令牌（?token= 或 X-BF-Token）。
    # 轻量插件须先经 /api/pair 的 HMAC 挑战验证服务端持有配对码，其扩展 Origin 才被信任。
    require_token = False
    auth_token = ""
    pair_secret = ""

    def log_message(self, fmt, *args):
        pass

    # --- 访问控制
    def _token_ok(self):
        want = str(getattr(self, "auth_token", "") or "")
        if not want:
            return False
        got = self.headers.get("X-BF-Token") or ""
        if not got:
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            got = (q.get("token") or [""])[0]
        import secrets
        if not got:
            return False
        try:                     # 按字节比较：非 ASCII 输入不会抛 TypeError
            return secrets.compare_digest(str(got).encode("utf-8"), want.encode("utf-8"))
        except Exception:  # noqa: BLE001
            return False

    def _pair_path(self):
        return urllib.parse.urlparse(self.path).path == "/api/pair"

    def _paired_extensions(self):
        try:
            cfg = self.engine.cfg
            sec = self._pair_secret_value()
            if not sec or str(cfg.get("paired_secret_fp") or "") != _secret_fp(sec):
                return set()          # 配对码已轮换/未绑定指纹：旧扩展登记失效
            return {str(x).strip().lower() for x in (cfg.get("paired_extensions") or [])}
        except Exception:  # noqa: BLE001
            return set()

    def _origin_ok(self):
        origin = self.headers.get("Origin")
        if not origin:
            return True         # 同源导航 / curl / 无 Origin 的扩展后台
        u = urllib.parse.urlparse(origin)
        if u.scheme in ("chrome-extension", "moz-extension", "safari-web-extension"):
            # 只有完成配对的扩展 Origin 才被信任；/api/pair 本身允许扩展先来做身份校验
            return self._pair_path() or (u.hostname or "").lower() in self._paired_extensions()
        port = self.server.server_address[1]
        return (u.scheme == "http" and u.hostname in ("127.0.0.1", "localhost", "::1")
                and (u.port or 80) == port)

    def _host_ok(self):
        """防 DNS rebinding：回环绑定时要求 Host 为回环地址；绑定到局域网/远程时由令牌/配对把关。"""
        host = (self.headers.get("Host") or "").strip()
        if not host:
            return True
        h = host.rsplit(":", 1)[0].strip("[]").lower()
        if h in ("127.0.0.1", "localhost", "::1"):
            return True
        bind_host = "127.0.0.1"
        try:
            bind_host = str(self.engine.cfg.get("host") or "127.0.0.1")
        except Exception:  # noqa: BLE001
            pass
        return not is_loopback_host(bind_host)

    def _pair_proof_ok(self):
        """扩展后台经 host_permissions 发起的 fetch 不带 Origin（Chromium 行为）；
        此类请求必须携带 X-BF-Pair: <unix秒>:<nonce>:<HMAC-SHA256(配对码, "bf-api\n方法\n路径\nts\nnonce")>。"""
        raw = self.headers.get("X-BF-Pair") or ""
        try:
            ts_s, nonce, mac = str(raw).split(":", 2)
            ts = int(ts_s)
        except Exception:  # noqa: BLE001
            return False
        if abs(time.time() - ts) > 120 or not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", nonce):
            return False
        sec = self._pair_secret_value()
        if not sec or not re.fullmatch(r"[0-9a-fA-F]{32,128}", mac):
            return False
        import hashlib
        import hmac
        want = hmac.new(sec.encode("utf-8"),
                        f"bf-api\n{self.command}\n{self.path}\n{ts}\n{nonce}".encode("utf-8"),
                        hashlib.sha256).hexdigest()
        if not hmac.compare_digest(mac.lower(), want):
            return False
        now = time.time()
        with _PAIR_NONCE_LOCK:            # 120 秒窗口内同一 nonce 只接受一次（防截获重放）
            for k, exp in list(_PAIR_NONCES.items()):
                if exp < now:
                    _PAIR_NONCES.pop(k, None)
            if nonce in _PAIR_NONCES:
                return False
            _PAIR_NONCES[nonce] = now + 130
        return True

    def _guard(self):
        token_ok = self._token_ok()
        if not self._host_ok():
            self._json({"error": "forbidden host"}, 403)
            return False
        if getattr(self, "require_token", False) and not token_ok:
            self._json({"error": "需要访问令牌：请用控制台地址里的 ?token=… 打开，或请求头携带 X-BF-Token",
                        "auth_required": True}, 401)
            return False
        if not token_ok:
            sfs = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
            if sfs == "cross-site":
                self._json({"error": "forbidden cross-site"}, 403)
                return False
            if sfs == "none":
                # Chromium 扩展后台/脚本请求不带 Origin；不能仅凭“无 Origin”放行，
                # 非导航请求（mode != navigate）必须携带配对签名或令牌。地址栏顶层导航仍允许。
                sfm = (self.headers.get("Sec-Fetch-Mode") or "").strip().lower()
                if sfm != "navigate" and not self._pair_proof_ok():
                    self._json({"error": "forbidden: 扩展/脚本请求需配对签名（X-BF-Pair）或访问令牌"}, 403)
                    return False
            if not self._origin_ok():
                self._json({"error": "forbidden origin"}, 403)
                return False
        return True

    def _cors(self):
        origin = self.headers.get("Origin")
        if origin and (self._token_ok() or self._origin_ok()):
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, X-BF-Token, X-BF-Pair")

    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self._cors()
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        # 预检只做 Host/Origin 与 CORS 放行；令牌在实际请求上强制（浏览器预检不会携带自定义头）
        if not self._host_ok() or not self._origin_ok():
            self.send_response(403)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(204)
        self._cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _pair_secret_value(self):
        sec = str(getattr(self, "pair_secret", "") or "")
        if sec:
            return sec
        eng = self.engine
        if not eng:
            return ""
        cfg = eng.cfg
        return str(cfg.get("access_token") or "").strip() or str(cfg.get("pair_secret") or "").strip()

    def _remember_extension(self, ext):
        try:
            remember_paired_extension(self.engine.cfg, self._pair_secret_value(), ext)
        except Exception:  # noqa: BLE001
            pass

    def _body(self):
        """读取并校验 JSON 请求体：必须是对象、不超过 1 MiB。"""
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise ValueError("非法的 Content-Length")
        if n <= 0:
            return {}
        if n > self.MAX_BODY:
            try:
                self.rfile.read(min(n, 4 << 20))   # 读掉少量超限数据再拒绝，避免客户端连接被重置
            except Exception:
                pass
            raise ValueError("请求体过大")
        raw = self.rfile.read(n)
        try:
            obj = json.loads(raw.decode("utf-8"))
        except Exception:
            raise ValueError("请求体不是合法 JSON")
        if not isinstance(obj, dict):
            raise ValueError("请求体必须是 JSON 对象")
        return obj

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        if path == "/api/ping":
            # 发现端点：不要求令牌/配对；令牌模式下只返回应用名与是否需要令牌，不泄露目录等信息
            if not self._host_ok():
                return self._json({"error": "forbidden host"}, 403)
            tok_mode = bool(getattr(self, "require_token", False))
            payload = {"ok": True, "app": "BiliFetch", "auth_required": tok_mode}
            if not tok_mode:
                eng = self.engine
                payload.update({
                    "ffmpeg": bool(ffmpeg_exe()),
                    "output_dir": str(eng.out_dir) if eng else "",
                    "listen_host": str(eng.cfg.get("host") or "") if eng else "",
                })
            return self._json(payload)
        if path == "/api/pair":
            # 扩展-服务端配对：HMAC-SHA256(配对码, nonce) 证明服务端持有共享密钥，不含敏感数据
            if not self._host_ok():
                return self._json({"error": "forbidden host"}, 403)
            q = urllib.parse.parse_qs(parsed.query)
            nonce = (q.get("nonce") or [""])[0]
            if not NONCE_RE.fullmatch(nonce):
                return self._json({"error": "nonce 非法（需 16-128 位字母数字/_-）"}, 400)
            secret = self._pair_secret_value()
            if not secret:
                return self._json({"error": "服务未生成配对码"}, 503)
            import hashlib
            import hmac
            mac = hmac.new(secret.encode("utf-8"), nonce.encode("utf-8"), hashlib.sha256).hexdigest()
            ext = (q.get("ext") or [""])[0]
            proof = (q.get("proof") or [""])[0]
            if ext and proof:
                # 扩展同时证明自己持有配对码，才把它的扩展 ID 记为已配对来源（后续 Origin 校验放行）
                ext_l = str(ext).strip().lower()
                want = hmac.new(secret.encode("utf-8"),
                                f"{nonce}:ext:{ext}".encode("utf-8"), hashlib.sha256).hexdigest()
                if EXT_ID_RE.fullmatch(ext_l) and hmac.compare_digest(str(proof).lower(), want):
                    self._remember_extension(ext_l)
            return self._json({"app": "BiliFetch", "v": 1, "mac": mac})
        if not self._guard():
            return
        if path == "/favicon.ico":
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if path in ("/", "/index.html"):
            f = WEB_DIR / "index.html"
            try:
                if not f.exists():
                    return self._json({"error": "web/index.html 缺失"}, 500)
                body = f.read_bytes()
            except OSError as e:
                if self.engine:
                    self.engine.log(f"读取控制台页面失败：{e}", "err")
                return self._json({"error": f"读取控制台页面失败：{e}"}, 500)
            cfg_obj = {
                "token": str(self.auth_token) if (getattr(self, "require_token", False)
                                                   and getattr(self, "auth_token", "")) else "",
                "pair": self._pair_secret_value() or "",
            }
            # 独立注入 JSON 配置脚本，前端读取 window.__BF_CONFIG__；不再依赖占位符替换顺序
            script = ("<script>window.__BF_CONFIG__ = "
                      + json.dumps(cfg_obj, ensure_ascii=True).replace("</", "<\\/")
                      + ";</script>").encode("utf-8")
            body = body.replace(b"<!--__BF_CONFIG__-->", script, 1)
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            # 含令牌/配对码的页面禁止缓存；并防点击劫持 / MIME 嗅探 / 被恶意站点 iframe 嵌入
            self.send_header("Cache-Control", "no-store")
            self.send_header("Pragma", "no-cache")
            self.send_header("Expires", "0")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Security-Policy", "frame-ancestors 'none'")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except OSError:
                pass
            return
        if path == "/api/state":
            return self._json(self.engine.snapshot())
        if path == "/api/ls":
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            try:
                return self._json(self.engine.list_dirs((q.get("path") or [""])[0]))
            except Exception as e:  # noqa: BLE001
                return self._json({"error": str(e)}, 400)
        m = re.match(r"^/api/file/([0-9a-f]+)$", path)
        if m:
            t = self.engine.tasks.get(m.group(1))
            fp = (t or {}).get("file")
            if not fp:
                return self._json({"error": "文件不存在"}, 404)
            p = Path(fp)
            try:
                fh = open(p, "rb")
            except FileNotFoundError:
                return self._json({"error": "文件不存在"}, 404)
            except OSError as e:
                if self.engine:
                    self.engine.log(f"打开下载文件失败 {fp}: {e}", "err")
                return self._json({"error": f"读取文件失败：{e}"}, 500)
            try:
                size = os.fstat(fh.fileno()).st_size
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Disposition",
                                 "attachment; filename*=UTF-8''" +
                                 urllib.parse.quote(p.name))
                self.send_header("Content-Length", str(size))
                self.end_headers()
                shutil.copyfileobj(fh, self.wfile, 1 << 20)
            except OSError as e:
                if self.engine and not isinstance(e, (BrokenPipeError, ConnectionResetError)):
                    self.engine.log(f"发送下载文件失败 {fp}: {e}", "err")
            finally:
                try:
                    fh.close()
                except OSError:
                    pass
            return
        return self._json({"error": "not found"}, 404)

    def do_POST(self):
        if not self._guard():
            return
        path = urllib.parse.urlparse(self.path).path
        try:
            body = self._body()
            preset = body.get("preset")
            if preset is not None:
                preset = str(preset).strip().lower()
                if preset not in VALID_PRESETS:
                    raise ValueError(f"preset 取值无效：{preset}")
            if path == "/api/probe":
                inp = body.get("input", "")
                if not isinstance(inp, str):
                    raise ValueError("input 必须是字符串")
                return self._json(self.engine.probe(inp, preset))
            if path == "/api/tasks":
                inp = body.get("input", "")
                if not isinstance(inp, str):
                    raise ValueError("input 必须是字符串")
                pages = body.get("pages")
                if pages is not None and not isinstance(pages, (str, int)):
                    raise ValueError("pages 必须是字符串或数字")
                fid = body.get("format_id")
                if fid is not None and not isinstance(fid, (str, int)):
                    raise ValueError("format_id 必须是字符串")
                created = self.engine.enqueue(inp, preset, str(fid) if fid else None,
                                              None if pages is None else str(pages))
                return self._json({"created": created})
            if path == "/api/login":
                return self._json(self.engine.session.refresh())
            if path == "/api/capture":
                mode = body.get("mode", "reuse")
                if mode not in ("reuse", "window"):
                    raise ValueError("mode 只能为 reuse 或 window")
                return self._json(self.engine.capture(mode))
            if path == "/api/clear":
                n = self.engine.clear_finished()
                return self._json({"ok": True, "removed": n})
            if path == "/api/purge":
                return self._json(self.engine.purge_cache())
            if path == "/api/config":
                newdir = self.engine.set_output_dir(body.get("output_dir", ""))
                return self._json({"ok": True, "output_dir": newdir})
            if path == "/api/session/import":
                cks = body.get("cookies")
                if cks is not None and not isinstance(cks, list):
                    raise ValueError("cookies 必须是数组")
                return self._json(self.engine.import_cookies(cks or []))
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


class _LocalServer(ThreadingHTTPServer):
    # Windows 上 SO_REUSEADDR 语义会导致“已占用端口也能 bind 成功”，必须关掉才能正确顺延
    allow_reuse_address = False
    daemon_threads = True


class _LocalServer6(_LocalServer):
    """IPv6 字面量 host（::1 / ::）需要 AF_INET6 服务器，否则 bind 必然失败。"""
    address_family = socket.AF_INET6


def is_local_bind_host(host):
    """host 是否为当前机器可绑定地址（回环/通配/本机网卡 IP/解析到本机的主机名）。
    仅本机地址才做已有实例探测；不可达/远端地址跳过探测，避免启动空等。"""
    h = str(host or "").strip()
    if not h or h in ("0.0.0.0", "::", "localhost") or is_loopback_host(h):
        return True
    try:
        infos = socket.getaddrinfo(h, None, type=socket.SOCK_STREAM)
    except OSError:
        return False
    for fam, _, _, _, sockaddr in infos:
        try:
            with socket.socket(fam, socket.SOCK_STREAM) as sk:
                sk.bind((sockaddr[0], 0))
            return True
        except OSError:
            continue
    return False


def _bind_server(host, port, span=12):
    """尝试从 port 起顺延绑定服务；返回 (httpd, actual_port, shifted, last_err)。"""
    srv_cls = _LocalServer6 if ":" in host else _LocalServer
    last_err = None
    for p in range(port, port + span):
        try:
            return srv_cls((host, p), Handler), p, (p != port), None
        except OSError as e:
            last_err = e
            continue
    return None, None, False, last_err


def find_running(host="127.0.0.1", start=8765, span=12, timeout=0.7):
    """探测本机正在运行的 BiliFetch 服务（端口可能已从 8765 顺延），返回控制台 URL 或空串。"""
    h = _url_host(host)
    for p in range(start, start + span):
        try:
            with urllib.request.urlopen(f"http://{h}:{p}/api/ping", timeout=timeout) as r:
                d = json.loads(r.read().decode("utf-8", "replace"))
            if isinstance(d, dict) and d.get("app") == "BiliFetch":
                return f"http://{h}:{p}/"
        except Exception:
            continue
    return ""


def serve(cfg):
    session = Session(cfg)
    print("正在检测登录状态…", flush=True)
    s = session.refresh()
    print(f"登录：{s['msg']}  {('用户=' + s['uname']) if s['uname'] else ''} "
          f"{('（大会员）' if s['vip'] else '')}", flush=True)
    host = str(cfg.get("host") or "127.0.0.1").strip() or "127.0.0.1"
    port = int(cfg["port"])

    # R2-M1 / R-L13：仅对本机可绑定地址做已有实例探测（不可达 host 跳过，避免 8s 空等）；
    # 非回环的本机地址用较短超时，探测失败/成功都很快。
    probe_host = "127.0.0.1" if host == "localhost" else connect_host(host)
    can_probe = is_local_bind_host(host)
    local_loop = is_loopback_host(host) or host in ("0.0.0.0", "::")
    existing = (find_running(probe_host, port, 12, timeout=(0.7 if local_loop else 0.25))
                if can_probe else "")
    if existing:
        print(f"检测到已有服务在运行（{existing}），本次启动不清理既有半成品", flush=True)

    loopback = is_loopback_host(host)
    token = str(cfg.get("access_token") or "").strip()
    if not loopback and not token:
        token = ensure_access_token(cfg)
        print("已启用访问令牌（绑定非回环地址）并写入 config.json 的 access_token", flush=True)
    require_token = (not loopback) or bool(token)
    Handler.require_token = require_token
    Handler.auth_token = token if require_token else ""
    pair_sec = ensure_pair_secret(cfg)          # 扩展配对码：有访问令牌时复用令牌，否则独立生成
    Handler.pair_secret = pair_sec

    # 先绑定端口再创建 Engine：端口顺延（第一个端口被占）同样视为存在共享输出目录的实例，
    # 避免第二实例在绑定前就清理另一实例的 .parts（R2-M1）。
    httpd, p, shifted, last_err = _bind_server(host, port)
    if httpd is None:
        e = last_err
        in_use = (getattr(e, "winerror", None) == 10048
                  or getattr(e, "errno", None) in (errno.EADDRINUSE, 10048))
        if in_use:
            sys.exit(f"端口被占用（{port}-{port + 11}）；请修改 config.json 的 port")
        sys.exit(f"无法绑定 host={host!r}（端口 {port}-{port + 11}）：{e}；"
                 "请检查 config.json 的 host（如 127.0.0.1 / 0.0.0.0 / ::1）与 port")
    shared = bool(existing) or shifted
    if shared and not existing:
        print("端口已顺延（可能有其它实例占用），按共享输出目录处理：不清理既有半成品", flush=True)
    engine = Engine(cfg, session, clean=not shared, shared=shared)
    engine.start_workers()
    Handler.engine = engine

    # 后台自动检测并抓一次登录态，避免阻塞服务启动
    threading.Thread(target=engine.auto_login, name="auto-login", daemon=True).start()
    open_host = connect_host(host)          # R-M2：:: → ::1（Windows IPv6 socket 默认 v6-only，127.0.0.1 不可达）
    url = f"http://{_url_host(open_host)}:{p}/" + (
        f"?token={urllib.parse.quote(token, safe='')}" if require_token else "")
    print(f"控制台：{url}\n扩展配对码：{pair_sec}\n输出目录：{engine.out_dir}"
          + ("\n访问令牌已启用：远程/局域网访问需带 ?token= 或请求头 X-BF-Token" if require_token else "")
          + "\n按 Ctrl+C 退出", flush=True)
    if cfg.get("auto_open_browser", True) and not os.environ.get("BILIFETCH_NO_OPEN"):
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已退出")


def cli(cfg, args):
    if args.cmd == "url":
        host = str(cfg.get("host") or "127.0.0.1").strip() or "127.0.0.1"
        probe_host = "127.0.0.1" if host == "localhost" else connect_host(host)
        try:
            base_port = int(cfg["port"])
        except (TypeError, ValueError):
            base_port = 8765
        u = find_running(probe_host, base_port, 12)
        if u:
            tok = str(cfg.get("access_token") or "").strip()
            if tok:
                u += "?token=" + urllib.parse.quote(tok, safe="")
            print(u)
            return
        sys.exit(1)
    session = Session(cfg)
    if args.cmd == "login":
        print(json.dumps(session.refresh(), ensure_ascii=False, indent=2))
        return
    engine = Engine(cfg, session, clean=False)   # CLI 不执行全局清理，避免误删同目录运行中实例的半成品
    engine.login_ready.set()
    session.refresh()
    if args.cmd == "probe":
        print(json.dumps(engine.probe(args.input, args.quality), ensure_ascii=False, indent=2))
        return
    if args.cmd == "add":
        created = engine.enqueue(args.input, args.quality, pages=args.pages)
        ids = [c["id"] for c in created]
        engine.start_workers()
        last = 0.0
        while True:
            alive = any(engine.tasks[i]["status"] in ("queued", "running", "retrying")
                        for i in ids)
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
                    choices=["serve", "login", "add", "probe", "url"])
    ap.add_argument("input", nargs="?", default="")
    ap.add_argument("--pages", default=None,
                    help="分P选择：留空=默认（链接带 ?p=N 仅下该页，否则全选）；"
                         "显式 全部/all=强制全选；也可填 3 / 1-4 / 1,3,5")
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
