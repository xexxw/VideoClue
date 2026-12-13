import json
import os
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
import wave
from http.server import ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from tests.test_regression import service_env
from vs_core.adapters.generic import GenericAdapter
from vs_core.adapters.share import canonical_identity, extract_link, mobile_link, redact_error_detail
from vs_core.errors import SourceError, ValidationError
from vs_core.models import Segment, VideoRef
from vs_core.pipeline import VideoSeekService
from vs_core.server import AppHandler, _pairing_token


class MobileShareTests(unittest.TestCase):
    def test_extract_link_and_cjk_delimiters(self):
        self.assertEqual(extract_link("【课程】https://b23.tv/abc，复制打开"), "https://b23.tv/abc")
        self.assertEqual(extract_link("看这个视频https://xhslink.com/a/123456、太干货了"), "https://xhslink.com/a/123456")
        self.assertEqual(extract_link("推荐 `https://v.douyin.com/abc/`!"), "https://v.douyin.com/abc/")
        with self.assertRaises(ValidationError):
            extract_link("https://b23.tv/a https://b23.tv/b")

    def test_douyin_and_canonical_identity(self):
        for url in ("https://www.douyin.com/?modal_id=123", "https://www.iesdouyin.com/share/video/123/"):
            self.assertEqual(mobile_link(url, 1), "https://www.douyin.com/video/123")
        self.assertEqual(
            canonical_identity("https://www.xiaohongshu.com/discovery/item/AbC123?xsec_token=secret"),
            ("xiaohongshu", "abc123", "https://www.xiaohongshu.com/explore/abc123"),
        )
        self.assertEqual(
            canonical_identity("https://www.douyin.com/?modal_id=74123456"),
            ("douyin", "74123456", "https://www.douyin.com/video/74123456"),
        )

    @patch("vs_core.adapters.share._location")
    def test_short_multihop_relative_and_evil_host_rejection(self, redirect):
        # 2-hop: http://xhslink.com -> https://xhslink.com -> relative protocol target
        redirect.side_effect = [
            "https://xhslink.com/a/123",
            "//www.xiaohongshu.com/discovery/item/abc?xsec_token=a%2Bb&x=1",
        ]
        self.assertEqual(
            mobile_link("http://xhslink.com/a/123", 1),
            "https://www.xiaohongshu.com/explore/abc?xsec_token=a%2Bb&x=1",
        )
        # Evil host must still be rejected
        redirect.side_effect = None
        redirect.return_value = "https://www.douyin.com.evil.example/video/123"
        with self.assertRaises(SourceError):
            mobile_link("https://v.douyin.com/abc/", 1)

    def test_redact_error_detail_strips_tokens_cookies_and_user_paths(self):
        raw = (
            "HTTP 403 for https://www.xiaohongshu.com/explore/abc?xsec_token=TOPSECRET&auth_key=XYZ "
            "Cookie: SESSDATA=abc123 path=/Users/alice/cookies.txt"
        )
        redacted = redact_error_detail(raw)
        self.assertNotIn("TOPSECRET", redacted)
        self.assertNotIn("XYZ", redacted)
        self.assertNotIn("abc123", redacted)
        self.assertNotIn("/Users/alice/", redacted)

    @patch("vs_core.adapters.media.shutil.which", side_effect=lambda x: x)
    @patch("vs_core.adapters.media._run")
    def test_cookie_copy_and_structured_redacted_error(self, run, which):
        def fake(args, timeout):
            jar = Path(args[args.index("--cookies") + 1])
            self.assertEqual(jar.read_text(), "original")
            jar.write_text("changed")
            return SimpleNamespace(returncode=0, stdout='{"id":"123","extractor_key":"Douyin"}')

        run.side_effect = fake
        with TemporaryDirectory() as tmp:
            jar = Path(tmp) / "export"
            jar.write_text("original")
            settings = SimpleNamespace(
                http_timeout=1, yt_cookies_file=str(jar), ytdlp_bin="yt-dlp",
                ffmpeg_bin="ffmpeg", ytdlp_js_runtime="",
            )
            parsed = GenericAdapter(settings, None).parse("https://www.douyin.com/?modal_id=123")
            self.assertEqual(parsed.videos[0].key, "douyin:123")
            self.assertEqual(jar.read_text(), "original")

            # Structured browser_import hint with redacted detail on failure
            run.side_effect = lambda args, timeout: SimpleNamespace(
                returncode=1, stdout="", stderr="ERROR: 403 xsec_token=SECRET999",
            )
            with self.assertRaises(SourceError) as ctx:
                GenericAdapter(settings, None).parse("https://www.xiaohongshu.com/explore/abcdef?xsec_token=SECRET999")
            err = ctx.exception.as_dict()
            self.assertEqual(err["platform"], "xiaohongshu")
            self.assertEqual(err["next_action"], "browser_import")
            self.assertNotIn("SECRET999", err.get("detail", ""))

    def test_batch_share_copy_pre_parse_dedup_and_unified_source_url_ingest(self):
        with TemporaryDirectory() as tmp, patch.dict(os.environ, service_env(tmp)):
            svc = VideoSeekService()
            # Pre-ingest a Douyin video via import_media with source_url
            wav1 = Path(tmp) / "clip1.wav"
            wav2 = Path(tmp) / "clip2.wav"
            for wav in (wav1, wav2):
                with wave.open(str(wav), "wb") as handle:
                    handle.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
                    handle.writeframes(b"\x00\x00" * 16000 * 2)

            class FakeEngine:
                name = "qwen-mlx"

                def transcribe(self, w, lang):
                    return [Segment(0.0, 2.0, "抖音测试转写")]

            with patch("vs_core.pipeline.select_engine", return_value=FakeEngine()), \
                    patch("vs_core.pipeline.normalize_audio", side_effect=lambda s, src, dst: src):
                r1 = svc.import_media(
                    wav1, title="抖音干货", source_url="https://www.douyin.com/?modal_id=987654",
                    author="测试博主", ingest_method="browser_fast", persist_local_path=True,
                )
                # Second import from a DIFFERENT temp file path must hit cache/dedup by stable key
                r2 = svc.import_media(
                    wav2, title="抖音干货", source_url="https://www.douyin.com/video/987654",
                    author="测试博主", ingest_method="browser_audio", persist_local_path=False,
                )
            self.assertEqual(r1["key"], "douyin:987654")
            self.assertFalse(r1["cached"])
            self.assertTrue(r2["cached"])
            row = svc.store.get_video("douyin:987654")
            self.assertEqual(row["url"], "https://www.douyin.com/video/987654")
            self.assertEqual(row["local_path"], str(wav1.resolve()))
            self.assertEqual(row["author"], "测试博主")
            self.assertEqual(row["ingest_method"], "browser_fast")

            # Batch import with share copy around the same Douyin URL skips without calling resolve()
            with patch("vs_core.pipeline.resolve", side_effect=AssertionError("should have skipped via ingested_urls")):
                batch = svc.process_batch(["7.15 复制打开抖音 https://www.douyin.com/video/987654 看看"])
            self.assertEqual(batch["errors"], [])
            self.assertEqual(len(batch["skipped"]), 1)
            self.assertEqual(batch["skipped"][0]["key"], "douyin:987654")

    def test_streaming_upload_pairing_auth_and_temp_cleanup(self):
        with TemporaryDirectory() as tmp, patch.dict(os.environ, service_env(tmp)):
            svc = VideoSeekService()
            handler = type("BoundHandler", (AppHandler,), {
                "service": svc, "settings": svc.settings, "web_dir": Path(tmp),
                "sse_queues": [], "sse_lock": threading.Lock(),
            })
            server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{port}"
            try:
                # 1. Pair to get local token
                with urllib.request.urlopen(f"{base}/api/pairing", timeout=5) as resp:
                    pair = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(pair["token"], _pairing_token(svc.settings))

                # 2. Missing token must return 401
                req_no_auth = urllib.request.Request(
                    f"{base}/api/ingest/upload", data=b"abc",
                    headers={"Content-Type": "audio/webm", "Content-Length": "3"}, method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as no_auth:
                    urllib.request.urlopen(req_no_auth, timeout=5)
                self.assertEqual(no_auth.exception.code, 401)

                # 3. Valid streaming upload with token creates job, preserves metadata, cleans temp file
                wav_path = Path(tmp) / "sample.wav"
                with wave.open(str(wav_path), "wb") as w:
                    w.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
                    w.writeframes(b"\x00\x00" * 16000)
                payload = wav_path.read_bytes()
                uploaded_paths: list[Path] = []

                class FakeEngine:
                    name = "qwen-mlx"

                    def transcribe(self, w, lang):
                        return [Segment(0.0, 1.0, "扩展采集测试")]

                def fake_norm(settings, src, dst):
                    uploaded_paths.append(Path(src))
                    return src

                with patch("vs_core.pipeline.select_engine", return_value=FakeEngine()), \
                        patch("vs_core.pipeline.normalize_audio", side_effect=fake_norm):
                    req_ok = urllib.request.Request(
                        f"{base}/api/ingest/upload",
                        data=payload,
                        headers={
                            "Content-Type": "audio/wav",
                            "Content-Length": str(len(payload)),
                            "X-VideoClue-Token": pair["token"],
                            "X-Video-Url": "https://www.xiaohongshu.com/explore/deadbeef1234",
                            "X-Video-Title": urllib.parse.quote("小红书测试"),
                            "X-Video-Author": urllib.parse.quote("作者甲"),
                            "X-Video-Platform": "xiaohongshu",
                            "X-Ingest-Method": "browser_audio",
                        },
                        method="POST",
                    )
                    with urllib.request.urlopen(req_ok, timeout=5) as resp:
                        self.assertEqual(resp.status, 202)
                        submitted = json.loads(resp.read().decode("utf-8"))
                    job_id = submitted["job_id"]
                    for _ in range(100):
                        st = svc.get_job_result(job_id)
                        if st and st["status"] != "PROCESSING":
                            break
                        time.sleep(0.02)
                self.assertEqual(st["status"], "READY")
                self.assertEqual(st["result"]["key"], "xiaohongshu:deadbeef1234")
                video_row = svc.store.get_video("xiaohongshu:deadbeef1234")
                self.assertEqual(video_row["url"], "https://www.xiaohongshu.com/explore/deadbeef1234")
                self.assertEqual(video_row["local_path"], "")  # temp upload path not persisted
                self.assertEqual(video_row["ingest_method"], "browser_audio")
                self.assertTrue(uploaded_paths)
                self.assertFalse(uploaded_paths[0].exists())  # temp upload cleaned up
            finally:
                server.shutdown()
                server.server_close()
