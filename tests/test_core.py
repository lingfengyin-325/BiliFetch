# -*- coding: utf-8 -*-
"""核心纯函数测试（不联网、不启服务）：分P解析 / 档位高度 / 配置校验 / 路径安全 / 完成标记。"""
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import bilidl  # noqa: E402


class TestPageSelector(unittest.TestCase):
    def test_valid(self):
        self.assertEqual(bilidl.parse_page_selector("3", 4), [3])
        self.assertEqual(bilidl.parse_page_selector("p2,P4", 4), [2, 4])
        self.assertEqual(bilidl.parse_page_selector("第2P", 4), [2])
        self.assertEqual(bilidl.parse_page_selector("1-4", 4), [1, 2, 3, 4])
        self.assertEqual(bilidl.parse_page_selector("3-", 4), [3, 4])
        self.assertEqual(bilidl.parse_page_selector("1,3,5".replace("5", "4"), 4), [1, 3, 4])
        self.assertEqual(bilidl.parse_page_selector("全部", 4), [1, 2, 3, 4])
        self.assertEqual(bilidl.parse_page_selector("", 3), [1, 2, 3])

    def test_invalid(self):
        for spec in ("3,abc", "1-5", "9", "0", "p", "1,,x"):
            with self.subTest(spec=spec):
                with self.assertRaises(ValueError) as cm:
                    bilidl.parse_page_selector(spec, 4)
                self.assertIn("分P选择无效", str(cm.exception))


class TestHeightAndLabel(unittest.TestCase):
    def test_ultrawide_uses_nominal(self):
        self.assertEqual(bilidl._h({"quality": 80, "width": 1920, "height": 816}), 1080)
        self.assertEqual(bilidl._h({"quality": 64, "width": 1280, "height": 720}), 720)
        self.assertEqual(bilidl._h({"quality": 120, "width": 3840, "height": 1600}), 2160)

    def test_fallback(self):
        self.assertEqual(bilidl._h({"width": 1920, "height": 816}), 816)
        self.assertEqual(bilidl._h({}), 0)


class TestConfigValidation(unittest.TestCase):
    def test_coerce_and_warn(self):
        cfg = dict(bilidl.DEFAULTS)
        cfg.update(workers="abc", port=70000, quality="weird", skip_existing="yes",
                   connections=0, auto_capture_wait=1, browser="EDGE", profile="  ")
        warns = []
        out = bilidl.validate_config(cfg, warns)
        self.assertEqual(out["workers"], 2)
        self.assertEqual(out["port"], 8765)
        self.assertEqual(out["quality"], "auto")
        self.assertEqual(out["connections"], 8)
        self.assertEqual(out["auto_capture_wait"], 150)
        self.assertEqual(out["browser"], "edge")
        self.assertEqual(out["profile"], "Default")
        self.assertIs(out["skip_existing"], True)
        self.assertEqual(len(warns), 6)


class TestPathSafety(unittest.TestCase):
    def test_reserved_names(self):
        self.assertEqual(bilidl.safe_component("CON"), "_CON")
        self.assertEqual(bilidl.safe_component("nul.txt"), "_nul.txt")
        self.assertEqual(bilidl.safe_component("com1"), "_com1")
        self.assertEqual(bilidl.safe_component("正常标题"), "正常标题")
        self.assertEqual(bilidl.safe_component('a/b:c*?'), "a b c")

    def test_fit_output_path(self):
        out = bilidl.fit_output_path(Path("C:/out") / ("a" * 120) / ("b" * 120 + ".mp4"))
        self.assertLessEqual(len(str(out)), 240)
        self.assertTrue(str(out).endswith(".mp4"))
        with self.assertRaises(RuntimeError):
            bilidl.fit_output_path(Path("C:/folder"), limit=3)   # 连盘符+文件名最小长度都不足


class TestUrlKeyAndDoneMarker(unittest.TestCase):
    """R-H3：流身份与临时签名 URL 解耦。"""

    def test_same_media_new_signature_same_key(self):
        a = "https://upos.example/upgcxcode/1/2/v.m4s?deadline=111&upsig=AAA&trid=1&platform=pc&mid=0"
        b = "https://upos.example/upgcxcode/1/2/v.m4s?deadline=999&upsig=BBB&trid=2&platform=pc&mid=0"
        self.assertEqual(bilidl._url_key(a), bilidl._url_key(b))
        c = "https://upos.example/upgcxcode/1/2/a.m4s?deadline=111&upsig=AAA"
        self.assertNotEqual(bilidl._url_key(a), bilidl._url_key(c))

    def test_marker_binding(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "v.m4s"
            p.write_bytes(b"x" * 1000)
            url = "https://cdn.example/v.m4s?deadline=111&upsig=AAA"
            bilidl._mark_done(p, url, 1000)
            self.assertTrue(bilidl._stream_complete(p, url))
            # 重解析后签名参数变化，同一媒体仍认可完成标记
            self.assertTrue(bilidl._stream_complete(p, url.replace("AA", "BB")))
            # 不同媒体路径不认可，防止拼接串流
            self.assertFalse(bilidl._stream_complete(p, "https://cdn.example/other.m4s?deadline=111"))
            p.write_bytes(b"x" * 999)
            self.assertFalse(bilidl._stream_complete(p, url))


class TestKeepPartsAndMisc(unittest.TestCase):
    def test_cleanup_task_files_keep_parts(self):
        with tempfile.TemporaryDirectory() as td:
            parts = Path(td) / ".parts" / "tid1"
            parts.mkdir(parents=True)
            v, a = parts / "v.m4s", parts / "a.m4s"
            v.write_bytes(b"v")
            a.write_bytes(b"a")
            bilidl.cleanup_task_files(parts, keep=True, files=(v, a))
            self.assertTrue(v.exists() and a.exists(), "keep_parts=true 必须保留媒体流中间文件")
            bilidl.cleanup_task_files(parts, keep=False, files=(v, a))
            self.assertFalse(v.exists() or a.exists() or parts.exists(), "keep_parts=false 应清理流文件与空目录")

    def test_login_wait_timeout(self):
        self.assertEqual(bilidl.login_wait_timeout({"auto_capture_wait": 150}), 180)
        self.assertGreaterEqual(bilidl.login_wait_timeout({"auto_capture_wait": 1}), 30)
        self.assertEqual(bilidl.login_wait_timeout({}), 180)

    def test_explain_audio_only(self):
        info = {"formats": [{"format_id": "a1", "acodec": "mp4a", "vcodec": "none", "url": "http://x/a"}]}
        notes = bilidl.explain(info, {"height": 0}, "auto", {"ok": True})
        self.assertTrue(any("未提供视频流" in n and "仅音频" in n for n in notes), notes)
        notes = bilidl.explain(info, None, "audio", {"ok": True})
        self.assertTrue(notes and notes[0].startswith("仅下载音频"), notes)


class TestFindRunning(unittest.TestCase):
    def test_scan(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                if self.path == "/api/ping":
                    b = b'{"ok":true,"app":"BiliFetch"}'
                    self.send_response(200)
                else:
                    b = b"{}"
                    self.send_response(404)
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            self.assertEqual(bilidl.find_running(start=port, span=1), f"http://127.0.0.1:{port}/")
        finally:
            srv.shutdown()
            srv.server_close()

        class H2(H):
            def do_GET(self):
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()

        srv2 = ThreadingHTTPServer(("127.0.0.1", 0), H2)
        port2 = srv2.server_address[1]
        threading.Thread(target=srv2.serve_forever, daemon=True).start()
        try:
            self.assertEqual(bilidl.find_running(start=port2, span=1), "")
        finally:
            srv2.shutdown()
            srv2.server_close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
