# -*- coding: utf-8 -*-
"""复审修复测试（不联网）：令牌/配对/Origin、页面头、登录等待取消、单流 .part 身份、目录白名单、队列规则。"""
import hashlib
import hmac
import http.client
import json
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import bilidl  # noqa: E402
import browser_session  # noqa: E402


def make_cfg(tmp: str, **over):
    cfg = dict(bilidl.DEFAULTS)
    cfg["output_dir"] = tmp
    cfg.update(over)
    return cfg


class _NoSession:
    """Handler 只用到 session.info / err 的最小子集。"""

    def __init__(self):
        self.info = {"ok": True, "checked": True, "uname": "t", "vip": False, "level": 5,
                     "msg": "已登录", "source": "test", "expire": 0}
        self.err = ""


class TestHttpAuth(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="bf-auth-")
        cfg = make_cfg(cls.tmp)
        cls.engine = bilidl.Engine(cfg, _NoSession(), clean=False)
        cls.engine.login_ready.set()
        bilidl.Handler.engine = cls.engine
        cls.srv = bilidl._LocalServer(("127.0.0.1", 0), bilidl.Handler)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        bilidl.Handler.require_token = False
        bilidl.Handler.auth_token = ""
        bilidl.Handler.pair_secret = ""

    def setUp(self):
        self._orig_save = bilidl.save_config
        bilidl.save_config = lambda cfg: None      # 防止测试写用户 config.json
        bilidl.Handler.require_token = False
        bilidl.Handler.auth_token = ""
        bilidl.Handler.pair_secret = ""
        self.engine.cfg["host"] = "127.0.0.1"
        self.engine.cfg["paired_extensions"] = []
        self.engine.cfg["paired_secret_fp"] = ""

    def tearDown(self):
        bilidl.save_config = self._orig_save

    def req(self, method, path, body=None, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        hdr = {"Host": f"127.0.0.1:{self.port}"}
        hdr.update(headers or {})
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            hdr.setdefault("Content-Type", "application/json")
        c.request(method, path, body=data, headers=hdr)
        r = c.getresponse()
        raw = r.read()
        hd = {k.lower(): v for k, v in r.getheaders()}
        c.close()
        try:
            j = json.loads(raw.decode("utf-8"))
        except Exception:
            j = raw
        return r.status, hd, j

    def test_loopback_default(self):
        st, hd, j = self.req("GET", "/api/state")
        self.assertEqual(st, 200)
        st, _, j = self.req("GET", "/api/ping", headers={"Host": "evil.example"})
        self.assertEqual(st, 403)
        st, _, j = self.req("GET", "/api/ping")
        self.assertEqual(st, 200)
        self.assertIs(j.get("auth_required"), False)
        self.assertIn("output_dir", j, "回环默认模式 ping 仍提供目录信息给本地页面")
        # 跨站 GET（无 Origin 的 no-cors 抓取）被 Sec-Fetch-Site 拒绝
        st, _, j = self.req("GET", "/api/state", headers={"Sec-Fetch-Site": "cross-site"})
        self.assertEqual(st, 403)
        st, _, j = self.req("GET", "/api/state", headers={"Origin": "https://evil.example"})
        self.assertEqual(st, 403)
        st, hd, j = self.req("GET", "/api/state",
                             headers={"Origin": f"http://127.0.0.1:{self.port}"})
        self.assertEqual(st, 200)
        self.assertEqual(hd.get("access-control-allow-origin"), f"http://127.0.0.1:{self.port}")
        # M-4：未配对的扩展 Origin 被拒绝；IPv6 回环 Origin 允许（L-3）
        st, _, _ = self.req("GET", "/api/state",
                            headers={"Origin": "chrome-extension://" + "a" * 32})
        self.assertEqual(st, 403)
        st, _, _ = self.req("GET", "/api/state",
                            headers={"Origin": f"http://[::1]:{self.port}"})
        self.assertEqual(st, 200)
        self.assertEqual(bilidl._url_host("::1"), "[::1]")

    def test_extension_background_requires_pair_proof(self):
        """R4-M1：扩展后台带 host_permissions 的 fetch 无 Origin（Sec-Fetch-Site: none, mode: cors），
        不能仅凭“无 Origin”放行；必须带配对码 HMAC 签名（X-BF-Pair）或令牌。"""
        sec = "p" * 32
        bilidl.Handler.pair_secret = sec
        bg = {"Sec-Fetch-Site": "none", "Sec-Fetch-Mode": "cors", "Sec-Fetch-Dest": "empty"}
        st, _, _ = self.req("GET", "/api/state", headers=bg)
        self.assertEqual(st, 403, "未配对扩展后台不得访问 API")
        ts = str(int(time.time()))
        nonce = "nonce1234567890ab"
        mac = hmac.new(sec.encode(), f"bf-api\nGET\n/api/state\n{ts}\n{nonce}".encode(),
                       hashlib.sha256).hexdigest()
        ok_headers = {**bg, "X-BF-Pair": f"{ts}:{nonce}:{mac}"}
        st, _, _ = self.req("GET", "/api/state", headers=ok_headers)
        self.assertEqual(st, 200, "已配对扩展后台的合法签名应放行")
        st, _, _ = self.req("GET", "/api/state", headers=ok_headers)
        self.assertEqual(st, 403, "L-7：同一 nonce 重放必须拒绝")
        # 过期 / 方法不匹配 / 错误签名拒绝
        old_ts = str(int(time.time()) - 1000)
        old_mac = hmac.new(sec.encode(), f"bf-api\nGET\n/api/state\n{old_ts}\n{nonce}".encode(),
                           hashlib.sha256).hexdigest()
        st, _, _ = self.req("GET", "/api/state", headers={**bg, "X-BF-Pair": f"{old_ts}:{nonce}:{old_mac}"})
        self.assertEqual(st, 403)
        st, _, _ = self.req("POST", "/api/clear", body={}, headers=ok_headers)
        self.assertEqual(st, 403, "签名绑定方法/路径，GET 签名不能用于 POST")
        # 顶层导航（地址栏打开控制台）仍允许
        st, _, _ = self.req("GET", "/", headers={"Sec-Fetch-Site": "none",
                                                 "Sec-Fetch-Mode": "navigate",
                                                 "Sec-Fetch-Dest": "document"})
        self.assertEqual(st, 200)
        # /api/ping 与 /api/pair 在未配对时仍可访问（发现与挑战握手）
        st, _, _ = self.req("GET", "/api/ping", headers=bg)
        self.assertEqual(st, 200)
        nonce2 = "pairnonce12345678"
        st, _, _ = self.req("GET", f"/api/pair?nonce={nonce2}", headers=bg)
        self.assertEqual(st, 200)

    def test_token_mode(self):
        tok = "tok-abc-12345678"
        bilidl.Handler.require_token = True
        bilidl.Handler.auth_token = tok
        st, _, j = self.req("GET", "/api/state")
        self.assertEqual(st, 401)
        self.assertTrue(j.get("auth_required"))
        st, _, j = self.req("GET", "/api/ping")
        self.assertEqual(st, 200)
        self.assertIs(j.get("auth_required"), True)
        # L-1：令牌模式下 ping 不泄露 output_dir / ffmpeg / listen_host
        self.assertEqual(set(j), {"ok", "app", "auth_required"})
        st, _, _ = self.req("GET", "/api/state", headers={"X-BF-Token": tok})
        self.assertEqual(st, 200)
        st, _, _ = self.req("GET", "/api/state?token=" + tok)
        self.assertEqual(st, 200)
        st, _, _ = self.req("GET", "/api/state", headers={"X-BF-Token": "wrong"})
        self.assertEqual(st, 401)
        st, _, _ = self.req("GET", "/api/state", headers={"X-BF-Token": "\xe9"})
        self.assertEqual(st, 401, "非 ASCII 令牌请求头不应导致 500")
        # 页面：无令牌 401；带令牌注入真实令牌，且响应禁止缓存（M-3）
        st, _, _ = self.req("GET", "/")
        self.assertEqual(st, 401)
        st, hd, body = self.req("GET", "/?token=" + tok)
        self.assertEqual(st, 200)
        # R-L15：改为 <head> 独立注入 JSON 配置，前端读取 window.__BF_CONFIG__（不依赖字符串替换顺序）
        self.assertIn(b"window.__BF_CONFIG__", body)
        self.assertIn(f'"token": "{tok}"'.encode(), body)
        self.assertNotIn(b"__BF_TOKEN__", body)
        self.assertEqual(hd.get("cache-control"), "no-store")
        self.assertEqual(hd.get("pragma"), "no-cache")
        # L-2：预检不要求令牌（浏览器预检不会带自定义头）；只做 Host/Origin 与 CORS
        st, _, _ = self.req("OPTIONS", "/api/state",
                            headers={"Origin": f"http://127.0.0.1:{self.port}"})
        self.assertEqual(st, 204)
        st, _, _ = self.req("OPTIONS", "/api/state", headers={"Origin": "https://evil.example"})
        self.assertEqual(st, 403)
        # 实际请求仍强制令牌；有效令牌可绕过 Origin（远程页面/扩展场景）
        st, hd, _ = self.req("GET", "/api/state",
                             headers={"Origin": "http://192.168.1.9:9999", "X-BF-Token": tok})
        self.assertEqual(st, 200)
        st, _, _ = self.req("POST", "/api/clear", body={}, headers={"X-BF-Token": tok})
        self.assertEqual(st, 200)

    def test_pair_handshake(self):
        sec = "b" * 32
        bilidl.Handler.pair_secret = sec
        st, _, j = self.req("GET", "/api/pair?nonce=short")
        self.assertEqual(st, 400)
        nonce = "n" * 24
        st, _, j = self.req("GET", "/api/pair?nonce=" + nonce)
        self.assertEqual(st, 200)
        self.assertEqual(j.get("app"), "BiliFetch")
        self.assertEqual(j.get("v"), 1)
        self.assertEqual(j["mac"], hmac.new(sec.encode(), nonce.encode(), hashlib.sha256).hexdigest())
        # 页面注入配对码（JSON 字符串安全注入）
        st, _, body = self.req("GET", "/")
        self.assertEqual(st, 200)
        self.assertIn(b"window.__BF_CONFIG__", body)
        self.assertIn(f'"pair": "{sec}"'.encode(), body)
        self.assertNotIn(b"__BF_PAIR_SECRET__", body)
        # 错误 proof 不登记扩展；正确 proof 登记后该扩展 Origin 被信任
        ext = "a" * 32
        bad = hmac.new(b"wrong", f"{nonce}:ext:{ext}".encode(), hashlib.sha256).hexdigest()
        self.req("GET", f"/api/pair?nonce={nonce}&ext={ext}&proof={bad}")
        self.assertEqual(self.engine.cfg["paired_extensions"], [])
        proof = hmac.new(sec.encode(), f"{nonce}:ext:{ext}".encode(), hashlib.sha256).hexdigest()
        self.req("GET", f"/api/pair?nonce={nonce}&ext={ext}&proof={proof}")
        self.assertIn(ext, self.engine.cfg["paired_extensions"])
        st, _, _ = self.req("GET", "/api/state", headers={"Origin": f"chrome-extension://{ext}"})
        self.assertEqual(st, 200)
        st, _, _ = self.req("GET", "/api/state",
                            headers={"Origin": "chrome-extension://" + "b" * 32})
        self.assertEqual(st, 403)
        self.assertEqual(self.engine.cfg.get("paired_secret_fp"), bilidl._secret_fp(sec))
        # 配对码轮换：旧扩展登记自动失效；重新配对会清空旧列表并只登记新扩展
        sec2 = "c" * 32
        bilidl.Handler.pair_secret = sec2
        st, _, _ = self.req("GET", "/api/state", headers={"Origin": f"chrome-extension://{ext}"})
        self.assertEqual(st, 403, "更改配对码后旧扩展必须失效")
        ext2 = "d" * 32
        proof2 = hmac.new(sec2.encode(), f"{nonce}:ext:{ext2}".encode(), hashlib.sha256).hexdigest()
        self.req("GET", f"/api/pair?nonce={nonce}&ext={ext2}&proof={proof2}")
        self.assertEqual(self.engine.cfg["paired_extensions"], [ext2], "轮换后重新配对应清掉旧 ID")
        st, _, _ = self.req("GET", "/api/state", headers={"Origin": f"chrome-extension://{ext2}"})
        self.assertEqual(st, 200)
        st, _, _ = self.req("GET", "/api/state", headers={"Origin": f"chrome-extension://{ext}"})
        self.assertEqual(st, 403)

    def test_non_loopback_binding_allows_lan_host_with_token(self):
        self.engine.cfg["host"] = "0.0.0.0"
        bilidl.Handler.require_token = True
        bilidl.Handler.auth_token = "tok-lan-12345678"
        st, _, _ = self.req("GET", "/api/state",
                            headers={"Host": "192.168.1.20:8765", "X-BF-Token": "tok-lan-12345678"})
        self.assertEqual(st, 200)
        st, _, _ = self.req("GET", "/api/state", headers={"Host": "192.168.1.20:8765"})
        self.assertEqual(st, 401)


class TestTokenValidation(unittest.TestCase):
    def test_bad_tokens_rejected(self):
        bads = ["short", "bad\"token" + "x" * 20, "令牌" * 10, "x" * 200, "a b" * 8, "<script>" + "x" * 16]
        for bad in bads:
            cfg = dict(bilidl.DEFAULTS)
            cfg["access_token"] = bad
            warns = []
            out = bilidl.validate_config(cfg, warns)
            self.assertEqual(out["access_token"], "", f"{bad!r} 应被拒绝")
            self.assertTrue(any("access_token" in w for w in warns), warns)
        cfg = dict(bilidl.DEFAULTS)
        cfg["access_token"] = "Ab-_" + "x" * 16
        out = bilidl.validate_config(cfg, [])
        self.assertEqual(out["access_token"], "Ab-_" + "x" * 16)
        cfg = dict(bilidl.DEFAULTS)
        cfg["browse_roots"] = ["D:/a", 3]
        out = bilidl.validate_config(cfg, [])
        self.assertEqual(out["browse_roots"], [], "非字符串数组应回退默认")
        # paired_extensions 在 DEFAULTS 内（重启不丢），且只保留合法扩展 ID
        self.assertIn("paired_extensions", bilidl.DEFAULTS)
        self.assertNotIn("paired_extensions", bilidl.CONFIG_RULES.get("__none__", ()))
        cfg = dict(bilidl.DEFAULTS)
        cfg["paired_extensions"] = ["a" * 32, "BAD-ID", "B" * 32]
        out = bilidl.validate_config(cfg, [])
        self.assertEqual(out["paired_extensions"], ["a" * 32, "b" * 32])

    def test_ensure_pair_secret(self):
        old_path = bilidl.CONFIG_PATH
        tmp = Path(tempfile.mkdtemp(prefix="bf-pair-"))
        try:
            bilidl.CONFIG_PATH = tmp / "config.json"
            cfg = dict(bilidl.DEFAULTS)
            sec = bilidl.ensure_pair_secret(cfg)
            self.assertEqual(len(sec), 32)
            self.assertRegex(sec, bilidl.TOKEN_RE)
            self.assertEqual(cfg["pair_secret"], sec)
            self.assertEqual(bilidl.ensure_pair_secret(cfg), sec, "已生成应复用")
            cfg2 = dict(bilidl.DEFAULTS)
            cfg2["access_token"] = "t" * 32
            self.assertEqual(bilidl.ensure_pair_secret(cfg2), "t" * 32, "令牌模式配对码即访问令牌")
        finally:
            bilidl.CONFIG_PATH = old_path


class TestConfigConcurrency(unittest.TestCase):
    def test_remember_extensions_concurrently(self):
        """R4-L2：并发登记扩展/保存配置不丢记录、不残留临时文件。"""
        old_path = bilidl.CONFIG_PATH
        tmp = Path(tempfile.mkdtemp(prefix="bf-cfgc-"))
        try:
            bilidl.CONFIG_PATH = tmp / "config.json"
            cfg = dict(bilidl.DEFAULTS)
            ids = ["a" * 31 + ch for ch in "abcdefgh"]
            threads = [threading.Thread(target=bilidl.remember_paired_extension,
                                        args=(cfg, "s" * 32, ext)) for ext in ids]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=5)
            self.assertEqual(len(cfg["paired_extensions"]), 8, cfg["paired_extensions"])
            saved = json.loads(bilidl.CONFIG_PATH.read_text("utf-8"))
            self.assertEqual(sorted(saved["paired_extensions"]), sorted(ids))
            self.assertEqual(saved.get("paired_secret_fp"), bilidl._secret_fp("s" * 32))
            self.assertEqual(list(tmp.glob("*.tmp")), [], "不应残留临时文件")
        finally:
            bilidl.CONFIG_PATH = old_path


class TestTokenGeneration(unittest.TestCase):
    def test_ensure_access_token(self):
        old_path = bilidl.CONFIG_PATH
        tmp = Path(tempfile.mkdtemp(prefix="bf-tok-"))
        try:
            bilidl.CONFIG_PATH = tmp / "config.json"
            cfg = dict(bilidl.DEFAULTS)
            tok = bilidl.ensure_access_token(cfg)
            self.assertEqual(len(tok), 32)
            self.assertRegex(tok, bilidl.TOKEN_RE)
            self.assertEqual(cfg["access_token"], tok)
            self.assertTrue(bilidl.CONFIG_PATH.exists())
            self.assertEqual(bilidl.ensure_access_token(cfg), tok, "已有令牌应复用")
        finally:
            bilidl.CONFIG_PATH = old_path


class _FileHandler(BaseHTTPRequestHandler):
    payload = bytes(range(256)) * 256          # 65536 字节
    requests = []
    support_range = True

    def log_message(self, *a):
        pass

    def do_GET(self):
        cls = type(self)
        cls.requests.append(self.headers.get("Range"))
        rng = self.headers.get("Range")
        if cls.support_range and rng and rng.startswith("bytes="):
            start = int(rng.split("=")[1].split("-")[0])
            body = cls.payload[start:]
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{len(cls.payload) - 1}/{len(cls.payload)}")
        else:
            body = cls.payload
            self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        # 首次请求只写一半就断开，模拟连接中断
        if len(cls.requests) == 1:
            self.wfile.write(body[:20000])
            self.wfile.flush()
            try:
                self.connection.close()
            except OSError:
                pass
            return
        self.wfile.write(body)


class TestSingleStreamResume(unittest.TestCase):
    def _serve(self, support_range, handler_cls=None):
        cls = handler_cls or type("H", (_FileHandler,), {
            "requests": [], "support_range": support_range, "payload": _FileHandler.payload})
        srv = ThreadingHTTPServer(("127.0.0.1", 0), cls)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        return srv, port, cls

    def test_resume_with_range(self):
        srv, port, h = self._serve(True)
        try:
            td = Path(tempfile.mkdtemp(prefix="bf-single-"))
            out = td / "v.m4s"
            url = f"http://127.0.0.1:{port}/f"
            meter = bilidl.Meter()
            bilidl._single_stream(url, {}, out, meter, threading.Event(), 3)
            self.assertEqual(out.read_bytes(), _FileHandler.payload)
            self.assertGreaterEqual(len(h.requests), 2)
            self.assertEqual(h.requests[1], "bytes=20000-", "第二次请求应从已落盘 20000 字节续传")
            self.assertFalse((td / "v.m4s.part").exists())
            self.assertFalse((td / "v.m4s.part.meta").exists(), "完成后应清理 .part.meta")
            self.assertEqual(meter.done, len(_FileHandler.payload), "进度不应虚增")
        finally:
            srv.shutdown()
            srv.server_close()

    def test_server_ignores_range_restarts_cleanly(self):
        srv, port, h = self._serve(False)
        try:
            td = Path(tempfile.mkdtemp(prefix="bf-single2-"))
            out = td / "v.m4s"
            meter = bilidl.Meter()
            bilidl._single_stream(f"http://127.0.0.1:{port}/f", {}, out, meter, threading.Event(), 2)
            self.assertEqual(out.read_bytes(), _FileHandler.payload)
            self.assertEqual(meter.done, len(_FileHandler.payload), "重写后进度应回滚，不重复累计")
        finally:
            srv.shutdown()
            srv.server_close()

    def test_part_bound_to_media_identity(self):
        """M-6：不同媒体源遗留的 .part 不得被当作前缀续传。"""
        class H2(BaseHTTPRequestHandler):
            seen = []

            def log_message(self, *a):
                pass

            def do_GET(self):
                H2.seen.append(self.headers.get("Range"))
                body = _FileHandler.payload
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        H2.seen = []
        srv, port, _ = self._serve(True, H2)
        try:
            td = Path(tempfile.mkdtemp(prefix="bf-part-"))
            out = td / "v.m4s"
            (td / "v.m4s.part").write_bytes(b"OLD-STALE-BYTES" * 8)
            (td / "v.m4s.part.meta").write_text(
                json.dumps({"url": bilidl._url_key("https://cdn/old/other.m4s")}), "utf-8")
            url = f"http://127.0.0.1:{port}/f"
            meter = bilidl.Meter()
            bilidl._single_stream(url, {}, out, meter, threading.Event(), 2)
            self.assertEqual(H2.seen[0], None, "源不匹配时不应带 Range 续用旧残片")
            self.assertEqual(out.read_bytes(), _FileHandler.payload, "旧残片不得混入新文件")
        finally:
            srv.shutdown()
            srv.server_close()

    def test_meta_preserved_after_416_drop(self):
        """L-2：416 丢弃残片后必须重建 .part.meta，后续失败/重试仍可续传。"""
        class H416NoCr(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                self.send_response(416)
                self.send_header("Content-Length", "0")
                self.end_headers()

        srv, port, _ = self._serve(True, H416NoCr)
        try:
            td = Path(tempfile.mkdtemp(prefix="bf-meta-"))
            out = td / "v.m4s"
            url = f"http://127.0.0.1:{port}/f"
            key = bilidl._url_key(url)
            (td / "v.m4s.part").write_bytes(b"x" * 100)
            (td / "v.m4s.part.meta").write_text(json.dumps({"url": key}), "utf-8")
            with self.assertRaises(Exception):
                bilidl._single_stream(url, {}, out, bilidl.Meter(), threading.Event(), 0)
            self.assertFalse((td / "v.m4s.part").exists())
            self.assertTrue((td / "v.m4s.part.meta").exists(), "416 丢残片后应重建 meta")
            self.assertEqual(json.loads((td / "v.m4s.part.meta").read_text("utf-8")).get("url"), key)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_416_without_content_range_not_treated_complete(self):
        """M-6：416 且无 Content-Range 证明时不能当作已写完。"""
        class H416(BaseHTTPRequestHandler):
            seen = []

            def log_message(self, *a):
                pass

            def do_GET(self):
                H416.seen.append(self.headers.get("Range"))
                if self.headers.get("Range"):
                    self.send_response(416)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                body = _FileHandler.payload
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        H416.seen = []
        srv, port, _ = self._serve(True, H416)
        try:
            td = Path(tempfile.mkdtemp(prefix="bf-416-"))
            out = td / "v.m4s"
            (td / "v.m4s.part").write_bytes(b"x" * 100)
            url = f"http://127.0.0.1:{port}/f"
            (td / "v.m4s.part.meta").write_text(json.dumps({"url": bilidl._url_key(url)}), "utf-8")
            bilidl._single_stream(url, {}, out, bilidl.Meter(), threading.Event(), 2)
            self.assertEqual(H416.seen[0], "bytes=100-")
            self.assertIsNone(H416.seen[1], "416 无 Content-Range 后应丢弃残片从头下载")
            self.assertEqual(out.read_bytes(), _FileHandler.payload)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_416_with_total_match_is_complete(self):
        """416 且 Content-Range 声明 total == 已写长度 → 认可残片即完整文件。"""
        class HDone(BaseHTTPRequestHandler):
            seen = []

            def log_message(self, *a):
                pass

            def do_GET(self):
                HDone.seen.append(self.headers.get("Range"))
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{len(_FileHandler.payload)}")
                self.send_header("Content-Length", "0")
                self.end_headers()

        HDone.seen = []
        srv, port, _ = self._serve(True, HDone)
        try:
            td = Path(tempfile.mkdtemp(prefix="bf-416ok-"))
            out = td / "v.m4s"
            (td / "v.m4s.part").write_bytes(_FileHandler.payload)
            url = f"http://127.0.0.1:{port}/f"
            (td / "v.m4s.part.meta").write_text(json.dumps({"url": bilidl._url_key(url)}), "utf-8")
            bilidl._single_stream(url, {}, out, bilidl.Meter(), threading.Event(), 0)
            self.assertEqual(HDone.seen, [f"bytes={len(_FileHandler.payload)}-"])
            self.assertEqual(out.read_bytes(), _FileHandler.payload)
        finally:
            srv.shutdown()
            srv.server_close()


class TestQueueRules(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="bf-q-")
        self.eng = bilidl.Engine(make_cfg(self.tmp), _NoSession(), clean=False)
        self.eng.login_ready.set()

    def _task(self, tid, **kw):
        t = {"id": tid, "url": "https://b/v", "preset": "auto", "page": 1, "format_id": None,
             "status": "queued", "title": "t", "error": "", "attempts": 0, "downloaded": 0,
             "total": None, "percent": None, "speed": 0, "eta": None, "finished": None}
        t.update(kw)
        return t

    def test_dedupe_key_includes_format_id(self):
        self.eng.tasks["a"] = self._task("a")
        self.assertIsNotNone(self.eng._find_duplicate("https://b/v", "auto", 1, None))
        self.assertIsNone(self.eng._find_duplicate("https://b/v", "auto", 1, "80"),
                          "同一视频不同 format_id 不应判重")
        self.assertIsNone(self.eng._find_duplicate("https://b/v", "auto", 2, None))
        self.eng.tasks["a"]["status"] = "done"
        self.assertIsNone(self.eng._find_duplicate("https://b/v", "auto", 1, None))

    def test_retry_respects_enqueue_lock(self):
        self.eng.tasks["x"] = self._task("x", status="failed")
        self.eng.enqueue_lock.acquire()
        done = []

        def go():
            done.append(self.eng.retry("x"))
        th = threading.Thread(target=go)
        th.start()
        time.sleep(0.25)
        self.assertEqual(done, [], "目录切换/入队持锁期间 retry 必须等待")
        self.assertEqual(self.eng.tasks["x"]["status"], "failed")
        self.eng.enqueue_lock.release()
        th.join(timeout=3)
        self.assertEqual(done, [True])
        self.assertEqual(self.eng.tasks["x"]["status"], "queued")


class TestCancelDuringLoginWait(unittest.TestCase):
    def test_cancel_interrupts_login_wait(self):
        """M-1：等待登录态（最长 180s）时必须能被取消迅速打断，且不进入解析/完成。"""
        tmp = tempfile.mkdtemp(prefix="bf-wait-")
        eng = bilidl.Engine(make_cfg(tmp), _NoSession(), clean=False)
        task = {"id": "t1", "url": "http://127.0.0.1:9/never", "bvid": "BVx", "title": "等待任务",
                "preset": "auto", "page": 1, "page_total": 1, "uploader": "", "cover": "",
                "duration": 0, "format_id": None, "status": "queued", "phase": "排队中",
                "downloaded": 0, "total": None, "percent": None, "speed": 0, "eta": None,
                "file": "", "quality": "", "notes": [], "error": "", "attempts": 0,
                "created": time.time(), "finished": None}
        eng.tasks["t1"] = task
        eng.order.append("t1")
        # login_ready 保持未置位：_run 会停在等待登录循环
        eng.start_workers()
        try:
            deadline = time.time() + 3
            while time.time() < deadline and task["status"] != "running":
                time.sleep(0.02)
            self.assertEqual(task["status"], "running")
            t0 = time.time()
            self.assertTrue(eng.cancel("t1"))
            deadline = time.time() + 3
            while time.time() < deadline and task["status"] != "canceled":
                time.sleep(0.03)
            self.assertEqual(task["status"], "canceled", task)
            self.assertLess(time.time() - t0, 2.0, "取消应迅速打断登录等待，而不是等到超时")
            self.assertNotEqual(task["phase"], "已完成")
            self.assertIsNone(task["finished"] if task["status"] == "done" else None)
        finally:
            eng.login_ready.set()


class TestBrowseWhitelist(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="bf-out-")
        self.eng = bilidl.Engine(make_cfg(self.tmp), _NoSession(), clean=False)

    def test_allowed_roots(self):
        r = self.eng.list_dirs(str(Path(self.tmp)))
        self.assertIn("dirs", r)
        r = self.eng.list_dirs(str(Path.home()))
        self.assertIn("dirs", r)
        drives = self.eng.list_dirs("")
        self.assertTrue(drives.get("drives"))
        if Path("C:/Windows").exists():
            with self.assertRaises(RuntimeError) as cm:
                self.eng.list_dirs("C:/Windows")
            self.assertIn("目录浏览受限", str(cm.exception))
            self.eng.cfg["browse_roots"] = ["C:/Windows"]
            self.assertIn("dirs", self.eng.list_dirs("C:/Windows"))

    def test_drive_root_allowed(self):
        roots = [f"{d}:\\" for d in "CDEFGH" if Path(f"{d}:\\").exists()]
        if roots:
            self.assertIn("dirs", self.eng.list_dirs(roots[0]))


class TestFirefoxRejected(unittest.TestCase):
    def test_capture_firefox_clear_error(self):
        cfg = dict(bilidl.DEFAULTS)
        cfg["browser"] = "firefox"
        with self.assertRaises(RuntimeError) as cm:
            browser_session.capture(cfg, tempfile.mkdtemp(prefix="bf-ff-"))
        self.assertIn("不支持", str(cm.exception))
        self.assertIn("firefox", str(cm.exception))


class TestReviewFixes(unittest.TestCase):
    """第 5 份审查报告（H/M/L）修复的回归用例。"""

    def test_pick_and_explain(self):
        def fmt(fid, qn, h, tbr, vc):
            return {"format_id": fid, "quality": qn, "height": h,
                    "width": 1920 if h == 1080 else 1280, "tbr": tbr, "vcodec": vc,
                    "url": "http://x/" + fid, "acodec": "none"}
        # M-1：1080p 分辨率优先，AVC 仅同分辨率次级
        f720 = fmt("64", 64, 720, 2500, "avc1")
        f1080_hevc = fmt("80", 80, 1080, 3000, "hev1")
        self.assertEqual(bilidl.pick([f720, f1080_hevc], "1080p")["format_id"], "80")
        # 1080p_high：720P60 高码率不能压过 1080P
        f720p60 = fmt("74", 74, 720, 6000, "hev1")
        f1080 = fmt("80", 80, 1080, 2000, "avc1")
        self.assertEqual(bilidl.pick([f720p60, f1080], "1080p_high")["format_id"], "80")
        # F-高码率档仍优先
        f1080p = fmt("112", 112, 1080, 5000, "avc1")
        self.assertEqual(bilidl.pick([f1080, f1080p], "1080p_high")["format_id"], "112")
        # explain 不再把“排序没选中”说成未提供
        info = {"formats": [fmt("64", 64, 720, 2500, "avc1"), fmt("32", 32, 480, 1000, "avc1")]}
        notes = bilidl.explain(info, bilidl.pick(bilidl.video_formats(info), "1080p"), "1080p", {"ok": True})
        self.assertTrue(any("未提供 1080P 档" in n and "720P/480P" in n for n in notes), notes)

    def test_norm_bvid_page_and_pick_pages(self):
        self.assertEqual(bilidl.norm_bvid("BV1xx411c7mD_p3"), "BV1xx411c7mD")
        self.assertEqual(bilidl.norm_bvid("https://www.bilibili.com/video/BV1xx411c7mD?p=3"), "BV1xx411c7mD")
        self.assertEqual(bilidl.url_page("https://www.bilibili.com/video/BV1xx411c7mD?p=3"), 3)
        self.assertEqual(bilidl.pick_pages(None, 4, 3), [3])      # 未传 pages：尊重 URL ?p
        self.assertEqual(bilidl.pick_pages("", 4, 2), [2])
        self.assertEqual(bilidl.pick_pages("all", 4, 3), [1, 2, 3, 4])   # 显式“全部”=全选
        self.assertEqual(bilidl.pick_pages("全部", 4, 2), [1, 2, 3, 4])
        self.assertEqual(bilidl.pick_pages(None, 4, 0), [1, 2, 3, 4])
        self.assertEqual(bilidl.pick_pages("1,4", 4, 3), [1, 4])
        with self.assertRaises(ValueError):
            bilidl.pick_pages(None, 4, 9)

    def test_make_ydl_opts_no_prefer_multi_flv(self):
        opts = bilidl.make_ydl_opts(dict(bilidl.DEFAULTS))
        self.assertNotIn("prefer_multi_flv", str(opts.get("extractor_args") or {}))
        self.assertNotIn("extractor_args", opts)

    def test_quality_tag(self):
        self.assertEqual(bilidl.quality_tag(None), "audio")
        self.assertEqual(bilidl.quality_tag({"quality": 112, "height": 1080}), "1080P高码率")
        self.assertEqual(bilidl.quality_tag({"quality": 125, "height": 2160}), "2160P-HDR")
        self.assertEqual(bilidl.quality_tag({"quality": 126, "height": 2160}), "2160P-杜比视界")
        self.assertEqual(bilidl.quality_tag({"quality": 80, "height": 1080}), "1080P")
        self.assertEqual(bilidl.quality_tag({"quality": 127, "height": 4320}), "8K")

    def test_fit_output_path_dir_stable(self):
        base = Path("C:/root")
        long_dir = "u" * 60
        p1 = bilidl.fit_output_path(base / long_dir / ("a" * 10 + ".mp4"), limit=120)
        p2 = bilidl.fit_output_path(base / long_dir / ("b" * 80 + ".mp4"), limit=120)
        self.assertEqual(p1.parent, p2.parent, "同一目录段不应随文件名长度被截成不同名字")
        self.assertLessEqual(len(str(p1)), 120)
        self.assertLessEqual(len(str(p2)), 120)

    def test_normalize_input_and_short_host(self):
        self.assertTrue(bilidl.is_short_url("https://b23.tv/xxxx"))
        self.assertTrue(bilidl.is_short_url("https://www.bilibili.com.evil/?u=b23.tv") is False)
        # L-10：仅子串含 b23.tv 不得触发短链请求
        with mock.patch.object(bilidl.urllib.request, "urlopen", side_effect=AssertionError("不应请求短链")):
            out = bilidl.normalize_input("看 http://127.0.0.1:9/foo?x=b23.tv！")
            self.assertEqual(out, "http://127.0.0.1:9/foo?x=b23.tv")

    def test_session_keeps_login_on_transport_error(self):
        tmp = Path(tempfile.mkdtemp(prefix="bf-sess2-"))
        (tmp / "cookies.txt").write_text(
            "# Netscape HTTP Cookie File\n.bilibili.com\tTRUE\t/\tFALSE\t4102444800\tSESSDATA\tabc123\n",
            "utf-8")
        cfg = dict(bilidl.DEFAULTS)
        cfg["browser"] = "none"
        sess = bilidl.Session(cfg, tool_dir=tmp)
        ok_info = {"ok": True, "checked": True, "uname": "u", "vip": True, "level": 5,
                   "msg": "已登录", "source": "缓存 cookies.txt"}
        net_info = {"ok": False, "checked": True, "uname": "", "vip": False, "level": 0,
                    "msg": "登录检测失败（网络/风控）：timed out", "source": "缓存 cookies.txt",
                    "transport_error": True}
        seq = {"n": 0}
        sess._query_nav = lambda: ok_info if seq["n"] == 0 else net_info
        self.assertTrue(sess.refresh()["ok"])
        seq["n"] = 1
        info = sess.refresh()
        self.assertTrue(info["ok"] and info["net_error"] and info["transport_error"], info)
        self.assertTrue(cfg["_cookies_ok"])
        self.assertIn("SESSDATA=abc123", sess.cookie_header())
        # 新会话首次就网络失败：保留本地 Cookie 供解析，不降级游客
        sess2 = bilidl.Session(cfg, tool_dir=tmp)
        sess2._query_nav = lambda: net_info
        info2 = sess2.refresh()
        self.assertTrue(info2["transport_error"] and info2["net_error"])
        self.assertTrue(cfg["_cookies_ok"])
        self.assertIn("SESSDATA=abc123", sess2.cookie_header())

    def test_probe_audio_default_format(self):
        tmp = tempfile.mkdtemp(prefix="bf-probe-")
        eng = bilidl.Engine(make_cfg(tmp), _NoSession(), clean=False)
        eng.login_ready.set()
        info = {"title": "纯音频", "uploader": "up", "formats": [
            {"format_id": "30280", "acodec": "mp4a.40.2", "vcodec": "none",
             "url": "http://a", "tbr": 192, "ext": "m4a"},
        ]}
        with mock.patch.object(bilidl, "resolve", return_value=info), \
             mock.patch.object(bilidl, "normalize_input", return_value="https://www.bilibili.com/video/BV1xx411c7mD"):
            p = eng.probe("x", "auto")
        self.assertEqual(p["default_format"], "30280", "纯音频稿件应默认选中音频选项")
        audio_opt = [o for o in p["options"] if o.get("audio_only")]
        self.assertTrue(audio_opt and audio_opt[0]["format_id"] == "30280")

    def test_netscape_sanitizes_and_keeps_format(self):
        tmp = tempfile.mkdtemp(prefix="bf-ck-")
        pth = Path(tmp) / "cookies.txt"
        browser_session.to_netscape([
            {"domain": ".bilibili.com", "name": "SESS	DATA", "value": "a\tb\r\nc",
             "path": "/", "expires": 4102444800, "hostOnly": False},
            {"domain": "evil.example", "name": "X", "value": "1"},
        ], pth)
        lines = [l for l in pth.read_text("utf-8").splitlines() if l and not l.startswith("#")]
        self.assertEqual(len(lines), 1, "非 bilibili 域 Cookie 不应写入")
        cols = lines[0].split("\t")
        self.assertEqual(len(cols), 7, "制表符/换行必须被清理，保持 7 列")
        self.assertEqual(cols[5], "SESSDATA")
        self.assertEqual(cols[6], "abc")

    def test_setup_bat_missing_venv_branch(self):
        """H-1：.venv 不存在时必须走 :make 创建分支（用桩命令做分支冒烟，不真正安装）。"""
        import os
        import subprocess
        if os.name != "nt":
            self.skipTest("仅 Windows 批处理")
        tmp = Path(tempfile.mkdtemp(prefix="bf-setup-"))
        raw = (Path(__file__).resolve().parents[1] / "setup.bat").read_bytes().decode("gbk")
        stub = raw.replace('python -m venv .venv', 'echo CREATE_VENV')
        stub = stub.replace(r'".venv\Scripts\python.exe" -m pip install -q -i https://pypi.tuna.tsinghua.edu.cn/simple -r requirements.txt',
                            'echo DEPS_OK')
        stub = stub.replace('pause', 'rem nopause')
        bat = tmp / "setup_smoke.bat"
        bat.write_bytes(stub.encode("gbk"))
        r = subprocess.run(["cmd", "/c", str(bat)], capture_output=True, cwd=str(tmp), timeout=30)
        out = (r.stdout or b"").decode("gbk", "replace")
        self.assertIn("CREATE_VENV", out, out)
        self.assertIn("DEPS_OK", out, out)

    def test_api_file_missing_returns_json_404(self):
        tmp = tempfile.mkdtemp(prefix="bf-file-")
        eng = bilidl.Engine(make_cfg(tmp), _NoSession(), clean=False)
        eng.login_ready.set()
        bilidl.Handler.engine = eng
        bilidl.Handler.require_token = False
        srv = bilidl._LocalServer(("127.0.0.1", 0), bilidl.Handler)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            c.request("GET", "/api/file/deadbeef", headers={"Host": f"127.0.0.1:{port}"})
            r = c.getresponse()
            data = json.loads(r.read().decode("utf-8"))
            c.close()
            self.assertEqual(r.status, 404)
            self.assertIn("error", data)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_enqueue_resolves_outside_lock(self):
        """L-5：网络解析在 enqueue_lock 之外，解析期间目录切换/重试仍可拿到锁。"""
        tmp = tempfile.mkdtemp(prefix="bf-lock-")
        eng = bilidl.Engine(make_cfg(tmp), _NoSession(), clean=False)
        eng.login_ready.set()
        started, release = threading.Event(), threading.Event()

        def fake_resolve(cfg, url):
            started.set()
            release.wait(3)
            return {"title": "t", "id": "BV1xx411c7mD",
                    "webpage_url": "https://www.bilibili.com/video/BV1xx411c7mD"}

        out = {}
        with mock.patch.object(bilidl, "resolve", side_effect=fake_resolve):
            th = threading.Thread(target=lambda: out.setdefault("r", eng.enqueue(
                "BV1xx411c7mD", "auto", None, "all")))
            th.start()
            self.assertTrue(started.wait(2))
            self.assertTrue(eng.enqueue_lock.acquire(blocking=False), "解析期间不应持有 enqueue_lock")
            eng.enqueue_lock.release()
            release.set()
            th.join(timeout=5)
        self.assertTrue(out.get("r") and out["r"][0]["dup"] is False)

    def test_local_server6_family(self):
        self.assertEqual(bilidl._LocalServer6.address_family, bilidl.socket.AF_INET6)
        self.assertFalse(bilidl._LocalServer.allow_reuse_address)

    def test_fit_output_path_preserves_base_dir(self):
        """R-H1：长 output_dir 不得被截断，结果必须仍在 base 目录下。"""
        out_dir = Path("D:////" + "a-very-long-output-directory-name-over-forty-chars" + "\\downloads")
        res = bilidl.fit_output_path(out_dir / "BV1xx411c7mD" / ("t" * 100 + ".mp4"),
                                     limit=240, base=out_dir)
        self.assertTrue(str(res).startswith(str(out_dir) + "\\"), str(res))
        self.assertEqual(res.parts[:len(out_dir.parts)], out_dir.parts)
        out_dir2 = Path("D:////" + "b" * 60 + "\\downloads")
        res2 = bilidl.fit_output_path(out_dir2 / "x" / "y.mp4", limit=240, base=out_dir2)
        self.assertTrue(str(res2).startswith(str(out_dir2) + "\\"), str(res2))

    def test_attach_page_suffix(self):
        # 标题含 p3 词元仍应追加 _p03；已有尾部 _p03 不重复；单条 page>1 也追加
        p1 = bilidl.attach_page_suffix(Path("x") / "BV1xx p3 标题.mp4", 3, 4)
        self.assertTrue(p1.stem.endswith("_p03"), p1)
        p2 = bilidl.attach_page_suffix(Path("x") / "标题_p03.mp4", 3, 4)
        self.assertEqual(p2.name, "标题_p03.mp4")
        p3 = bilidl.attach_page_suffix(Path("x") / "标题.mp4", 3, 1)
        self.assertTrue(p3.stem.endswith("_p03"), p3)
        p4 = bilidl.attach_page_suffix(Path("x") / "标题.mp4", 1, 1)
        self.assertEqual(p4.name, "标题.mp4")
        # R2-L3：yt-dlp 标题已自带 " p03 分P名" 时不再重复追加 _p03
        p5 = bilidl.attach_page_suffix(Path("x") / "20261216_BV1xx_标题 p03 分P名[1080P].mp4", 3, 4)
        self.assertEqual(p5.name, "20261216_BV1xx_标题 p03 分P名[1080P].mp4")

    def test_shared_engine_purge_disabled(self):
        tmp = tempfile.mkdtemp(prefix="bf-shared-")
        eng = bilidl.Engine(make_cfg(tmp), _NoSession(), clean=False, shared=True)
        d = eng.parts_dir / "other-instance-task"
        d.mkdir(parents=True)
        (d / "v.m4s").write_bytes(b"x")
        self.assertEqual(eng.purge_cache(), 0)
        self.assertTrue(d.exists(), "共享输出目录时不得清其它实例半成品")

    def test_connect_host_and_ipv6_wildcard_discovery(self):
        self.assertEqual(bilidl.connect_host("::"), "::1")
        self.assertEqual(bilidl.connect_host("0.0.0.0"), "127.0.0.1")
        self.assertEqual(bilidl.connect_host("127.0.0.1"), "127.0.0.1")
        tmp = tempfile.mkdtemp(prefix="bf-v6-")
        eng = bilidl.Engine(make_cfg(tmp, host="::"), _NoSession(), clean=False)
        eng.login_ready.set()
        bilidl.Handler.engine = eng
        try:
            srv = bilidl._LocalServer6(("::", 0), bilidl.Handler)
        except OSError as e:
            self.skipTest(f"本机不支持 IPv6 绑定：{e}")
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            u = bilidl.find_running("::1", port, 1)
            self.assertEqual(u, f"http://[::1]:{port}/")
        finally:
            srv.shutdown()
            srv.server_close()

    def test_pick_audio_aac_and_explain_consistency(self):
        """R-M3：ext=m4a 的 EC-3 不得当作 AAC 优先；explain 与 pick_audio 一致。"""
        aac = {"format_id": "30280", "acodec": "mp4a.40.2", "vcodec": "none",
               "url": "http://a", "tbr": 192, "ext": "m4a"}
        ec3 = {"format_id": "30250", "acodec": "ec-3", "vcodec": "none",
               "url": "http://d", "tbr": 448, "ext": "m4a"}
        flac = {"format_id": "30251", "acodec": "flac", "vcodec": "none",
                "url": "http://f", "tbr": 900, "ext": "flac"}
        info = {"formats": [ec3, flac, aac]}
        auds = bilidl.audio_formats(info)
        self.assertEqual(auds[0]["format_id"], "30251")      # 按 tbr 降序 FLAC 在前
        self.assertEqual(bilidl.pick_audio(auds)["format_id"], "30280")
        notes = bilidl.explain(info, None, "audio", {"ok": True})
        self.assertIn("mp4a.40.2", notes[0])
        # 无 AAC 时普通非 EC-3 音轨优先于 EC-3
        other = {"format_id": "30252", "acodec": "flac2", "vcodec": "none",
                 "url": "http://g", "tbr": 300}
        self.assertEqual(bilidl.pick_audio([ec3, other])["format_id"], "30252")
        # 仅 EC-3 时回退 EC-3
        self.assertEqual(bilidl.pick_audio([ec3])["format_id"], "30250")

    def test_session_no_revive_after_auth_failure_and_risk_code(self):
        tmp = Path(tempfile.mkdtemp(prefix="bf-sess3-"))
        (tmp / "cookies.txt").write_text(
            "# Netscape HTTP Cookie File\n.bilibili.com\tTRUE\t/\tFALSE\t4102444800\tSESSDATA\tabc123\n",
            "utf-8")
        cfg = dict(bilidl.DEFAULTS)
        cfg["browser"] = "none"
        sess = bilidl.Session(cfg, tool_dir=tmp)
        ok_info = {"ok": True, "checked": True, "uname": "olduser", "vip": True, "level": 5,
                   "msg": "已登录", "source": "缓存 cookies.txt"}
        auth_fail = {"ok": False, "checked": True, "uname": "", "vip": False, "level": 0,
                     "msg": "未登录：登录态无效", "source": "缓存 cookies.txt"}
        net_fail = {"ok": False, "checked": True, "uname": "", "vip": False, "level": 0,
                    "msg": "登录检测失败（网络/风控）：timed out",
                    "source": "缓存 cookies.txt", "transport_error": True}
        seq = iter([ok_info, auth_fail, net_fail, net_fail])
        sess._query_nav = lambda: next(seq)
        self.assertTrue(sess.refresh()["ok"])
        self.assertFalse(sess.refresh()["ok"])
        self.assertIsNone(sess.last_good, "明确认证失败后必须清空 last_good")
        self.assertFalse(cfg["_cookies_ok"])
        self.assertNotIn("SESSDATA", sess.cookie_header())
        info = sess.refresh()
        self.assertFalse(info["ok"], "已明确失效的旧会话不得被后续传输错误复活")
        self.assertFalse(cfg["_cookies_ok"])
        self.assertNotIn("SESSDATA", sess.cookie_header())

        # HTTP 200 + 风控业务码应标记 transport_error
        class FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return json.dumps({"code": -412, "message": "请求被拦截", "data": {}}).encode()

        sess3 = bilidl.Session(dict(cfg), tool_dir=tmp)
        with mock.patch.object(bilidl.urllib.request, "urlopen", return_value=FakeResp()):
            inf = sess3._query_nav()
        self.assertFalse(inf["ok"])
        self.assertTrue(inf.get("transport_error"), inf)

        # 保留分支（无 last_good 的传输错误）标记 retained=True，供 UI/explain 区分
        cfg4 = dict(cfg)
        sess4 = bilidl.Session(cfg4, tool_dir=tmp)
        sess4._query_nav = lambda: dict(net_fail)
        inf4 = sess4.refresh()
        self.assertTrue(inf4.get("retained") and inf4.get("net_error"), inf4)
        self.assertTrue(cfg4["_cookies_ok"])
        self.assertIn("SESSDATA=abc123", sess4.cookie_header())

    def test_browser_direct_jar_retained_on_transport_error(self):
        tmp = Path(tempfile.mkdtemp(prefix="bf-sess4-"))
        cfg = dict(bilidl.DEFAULTS)
        cfg["browser"] = "edge"
        sess = bilidl.Session(cfg, tool_dir=tmp)

        def fake_browser():
            Path(tmp / "cookies.txt").write_text(
                "# Netscape HTTP Cookie File\n.bilibili.com\tTRUE\t/\tFALSE\t4102444800\tSESSDATA\tbr123\n",
                "utf-8")
            return sess._load_file(tmp / "cookies.txt")

        def nav_transport():
            return {"ok": False, "checked": True, "uname": "", "vip": False, "level": 0,
                    "msg": "登录检测失败（网络/风控）：timeout", "source": sess.source,
                    "transport_error": True}

        sess._from_browser = fake_browser
        sess._query_nav = nav_transport
        inf = sess.refresh()
        self.assertTrue(inf.get("retained") and inf.get("transport_error"), inf)
        self.assertTrue(cfg["_cookies_ok"])
        self.assertIn("SESSDATA=br123", sess.cookie_header())

    def test_explain_retained_not_logged_out(self):
        info = {"formats": [{"format_id": "64", "quality": 64, "height": 720, "width": 1280,
                             "vcodec": "avc1", "acodec": "none", "url": "http://v", "tbr": 2000}]}
        notes = bilidl.explain(info, info["formats"][0], "720p", {"ok": False, "retained": True})
        self.assertFalse(any("未检测到登录态" in n for n in notes), notes)

    def test_is_local_bind_host_and_bind_shift(self):
        """R2-M1：本机地址可探测（含局域网 IP），不可达地址跳过；端口占用时绑定顺延并标记 shifted。"""
        self.assertTrue(bilidl.is_local_bind_host("127.0.0.1"))
        self.assertTrue(bilidl.is_local_bind_host("0.0.0.0"))
        self.assertFalse(bilidl.is_local_bind_host("203.0.113.254"))   # 文档保留地址，本机不可绑定
        tmp = tempfile.mkdtemp(prefix="bf-bind-")
        eng = bilidl.Engine(make_cfg(tmp), _NoSession(), clean=False)
        eng.login_ready.set()
        bilidl.Handler.engine = eng
        bilidl.Handler.require_token = False
        first = bilidl._LocalServer(("127.0.0.1", 0), bilidl.Handler)
        port = first.server_address[1]
        try:
            httpd, p, shifted, err = bilidl._bind_server("127.0.0.1", port, 2)
            self.assertIsNotNone(httpd)
            self.assertTrue(shifted, "首端口被占应顺延并标记 shifted")
            self.assertGreater(p, port)
            httpd.server_close()
        finally:
            first.server_close()

    def test_local_lan_host_existing_detection_and_shared_no_purge(self):
        """R2-M1：非回环本机地址能探测到已有实例；第二实例 shared 不清理预置 .parts。"""
        import socket as _s
        try:
            ip = _s.gethostbyname(_s.gethostname())
        except OSError:
            self.skipTest("无法获取本机主机名 IP")
        if ip.startswith("127."):
            self.skipTest("本机主机名解析为回环，无法构造非回环 host 场景")
        self.assertTrue(bilidl.is_local_bind_host(ip), f"{ip} 应为可绑定本机地址")
        tmp = tempfile.mkdtemp(prefix="bf-lan-")
        cfg = make_cfg(tmp, host=ip)
        eng = bilidl.Engine(cfg, _NoSession(), clean=False)
        eng.login_ready.set()
        bilidl.Handler.engine = eng
        bilidl.Handler.require_token = False
        try:
            srv = bilidl._LocalServer((ip, 0), bilidl.Handler)
        except OSError as e:
            self.skipTest(f"无法在 {ip} 绑定：{e}")
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            u = bilidl.find_running(ip, port, 1, timeout=0.25)
            self.assertEqual(u, f"http://{ip}:{port}/")
            d = eng.parts_dir / "inst-first" / "task1"
            d.mkdir(parents=True)
            v = d / "v.m4s"
            v.write_bytes(b"x")
            # serve 在该场景会以 shared=True/clean=False 创建第二实例
            bilidl.Engine(cfg, _NoSession(), clean=True, shared=True)   # serve 在该场景创建第二实例
            self.assertTrue(v.exists(), "第二实例不得清理共享输出目录的既有 .parts")
        finally:
            srv.shutdown()
            srv.server_close()

    def test_parts_instance_isolation_and_legacy_cleanup(self):
        """R2-L7：不同实例按 inst-<id> 隔离；清理只动本实例；启动仅清旧版无主目录。"""
        tmp = tempfile.mkdtemp(prefix="bf-parts2-")
        cfg = make_cfg(tmp)
        e1 = bilidl.Engine(cfg, _NoSession(), clean=False)
        e2 = bilidl.Engine(cfg, _NoSession(), clean=False)
        self.assertNotEqual(e1.instance_dir, e2.instance_dir)
        d1 = e1.instance_dir / "task-a"
        d1.mkdir(parents=True)
        (d1 / "v.m4s").write_bytes(b"a" * 10)
        e2.purge_cache()
        self.assertTrue(d1.exists(), "实例 2 清理不得删除实例 1 的半成品")
        d2 = e2.instance_dir / "task-b"
        d2.mkdir(parents=True)
        (d2 / "v.m4s").write_bytes(b"b" * 10)
        res = e2.purge_cache()
        self.assertGreaterEqual(res["removed"], 1)
        self.assertFalse(d2.exists(), "本实例已结束任务的半成品应被清理")
        self.assertTrue(d1.exists())
        # 启动清理：旧版直接放在 .parts 下的无主目录被清；其它 inst-* 目录保留
        legacy = e1.parts_dir / "legacy-task"
        legacy.mkdir(parents=True)
        (legacy / "v.m4s").write_bytes(b"x")
        other = e1.parts_dir / "inst-other" / "t"
        other.mkdir(parents=True)
        (other / "v.m4s").write_bytes(b"y")
        bilidl.Engine(cfg, _NoSession(), clean=True, shared=False)
        self.assertFalse(legacy.exists(), "旧版无主目录应在启动时清理")
        self.assertTrue(other.exists(), "其它实例 inst-* 目录不得被启动清理")

    def test_session_retained_candidate_order_and_content_fp(self):
        """R2-L1/L2：已判失效候选不覆盖有效候选；指纹按内容哈希，重写同内容不变。"""
        tmp = Path(tempfile.mkdtemp(prefix="bf-sess5-"))
        cache = tmp / "cookies.txt"
        alt = tmp / "cookies_alt.txt"
        alt.write_text("# Netscape HTTP Cookie File\n.bilibili.com\tTRUE\t/\tFALSE\t4102444800\tSESSDATA\talt\n",
                       "utf-8")
        cfg = dict(bilidl.DEFAULTS)
        cfg["browser"] = "none"
        cfg["cookies_file"] = str(alt)
        sess = bilidl.Session(cfg, tool_dir=tmp)
        auth_fail = {"ok": False, "checked": True, "uname": "", "vip": False, "level": 0,
                     "msg": "未登录", "source": "配置 cookies_alt.txt"}
        net_fail = {"ok": False, "checked": True, "uname": "", "vip": False, "level": 0,
                    "msg": "登录检测失败（网络/风控）：timeout", "transport_error": True}
        sess._query_nav = lambda: dict(auth_fail)
        sess.refresh()                         # alt 明确认证失败 → 记录指纹
        self.assertTrue(sess.auth_failed_fps)
        # 新增 cache 文件（第一候选），两者都传输失败
        cache.write_text("# Netscape HTTP Cookie File\n.bilibili.com\tTRUE\t/\tFALSE\t4102444800\tSESSDATA\tcache\n",
                         "utf-8")
        sess._query_nav = lambda: dict(net_fail)
        inf = sess.refresh()
        self.assertTrue(inf.get("retained"), inf)
        self.assertIn("SESSDATA=cache", sess.cookie_header(), "应保留未失效的 cache 候选而非被失效候选覆盖")
        # 内容哈希指纹：重写同内容（mtime 变化）指纹不变；改内容指纹变化
        fp1 = bilidl.Session._file_fp(cache)
        cache.write_text(cache.read_text("utf-8"), "utf-8")
        self.assertEqual(bilidl.Session._file_fp(cache), fp1)
        cache.write_text(cache.read_text("utf-8") + "# change\n", "utf-8")
        self.assertNotEqual(bilidl.Session._file_fp(cache), fp1)

    def test_capture_and_import_retained_ok(self):
        """R2-L5：nav 传输错误但 Cookie 已保留时 capture/import 返回 ok=True + retained。"""
        import browser_session as bs
        tmp = tempfile.mkdtemp(prefix="bf-cap2-")
        cfg = make_cfg(tmp)
        sess = _NoSession()
        sess.cache = Path(tmp) / "cookies.txt"
        sess.refresh = lambda: {"ok": False, "retained": True, "uname": "", "vip": False,
                                "level": 0, "msg": "登录检测失败（网络/风控），已保留本地 Cookie"}
        eng = bilidl.Engine(cfg, sess, clean=False)
        orig_capture = bs.capture
        bs.capture = lambda *a, **k: (str(sess.cache), {"count": 1, "mode": "reuse"})
        try:
            r = eng.capture("reuse", wait=1)
        finally:
            bs.capture = orig_capture
        self.assertTrue(r["ok"] and r.get("retained"), r)
        r2 = eng.import_cookies([{"domain": ".bilibili.com", "name": "SESSDATA", "value": "x"}])
        self.assertTrue(r2["ok"] and r2.get("retained"), r2)

    def test_fit_output_path_min_keep_boundary(self):
        """R2-L8：长输出目录下允许文件名主体缩到 1 字符；目录本身超限时明确报错。"""
        base = Path("C:/" + "a" * 231)          # str(base) 长度 234
        res = bilidl.fit_output_path(base / "title.mp4", limit=240, base=base)
        self.assertTrue(str(res).startswith(str(base) + "\\"), str(res))
        self.assertLessEqual(len(str(res)), 240)
        self.assertTrue(res.name.endswith(".mp4"))
        too_long = Path("C:/" + "b" * 245)
        with self.assertRaises(RuntimeError) as cm:
            bilidl.fit_output_path(too_long / "a.mp4", limit=240, base=too_long)
        self.assertIn("输出目录", str(cm.exception))

    def test_cli_help_pages_semantics(self):
        import subprocess
        import sys as _sys
        r = subprocess.run([_sys.executable, str(Path(__file__).resolve().parents[1] / "bilidl.py"), "--help"],
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20)
        out = (r.stdout or "") + (r.stderr or "")
        self.assertIn("留空=默认", out)
        self.assertIn("显式 全部/all=强制全选", out)

    def test_capture_window_early_close_fast_fail(self):
        """M-6：用户提前关闭独立登录窗口时应立即失败，不空等 auto_capture_wait。"""
        import browser_session as bs
        tmp = tempfile.mkdtemp(prefix="bf-win-")
        cfg = dict(bilidl.DEFAULTS)
        cfg["browser"] = "edge"

        class DummyProc:
            pid = 999999

            def poll(self):
                return 0                    # 浏览器已退出

            def terminate(self):
                pass

            def kill(self):
                pass

            def wait(self, timeout=None):
                return 0

        orig_find, orig_launch = bs.find_browser, bs._launch
        bs.find_browser = lambda name="edge": "fake-browser.exe"
        bs._launch = lambda *a, **k: DummyProc()
        try:
            t0 = time.time()
            with self.assertRaises(RuntimeError) as cm:
                bs.capture(cfg, tmp, mode="window", wait_login=10, log=lambda m: None)
            self.assertIn("登录窗口", str(cm.exception), str(cm.exception))
            self.assertLess(time.time() - t0, 3.0, "关闭窗口后应尽快失败，而不是等 wait_login")
        finally:
            bs.find_browser, bs._launch = orig_find, orig_launch

    def test_capture_mode_validated(self):
        # 复用 TestHttpAuth 的类对象需在类内；这里新建轻量 Handler 客户端
        tmp = tempfile.mkdtemp(prefix="bf-capmode-")
        cfg = make_cfg(tmp)
        eng = bilidl.Engine(cfg, _NoSession(), clean=False)
        eng.login_ready.set()
        bilidl.Handler.engine = eng
        bilidl.Handler.require_token = False
        srv = bilidl._LocalServer(("127.0.0.1", 0), bilidl.Handler)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            c.request("POST", "/api/capture", body=json.dumps({"mode": "bogus"}).encode(),
                      headers={"Content-Type": "application/json", "Host": f"127.0.0.1:{port}"})
            r = c.getresponse()
            data = json.loads(r.read().decode("utf-8"))
            c.close()
            self.assertEqual(r.status, 400)
            self.assertIn("mode", data.get("error", ""))
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
