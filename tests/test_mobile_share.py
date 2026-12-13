import json
import os
import shutil
import subprocess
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
from vs_core.server import AppHandler, PairingRegistry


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

    def test_partial_recording_never_blocks_complete_import_or_language_change(self):
        with TemporaryDirectory() as tmp, patch.dict(os.environ, service_env(tmp)):
            svc = VideoSeekService()
            wav2 = Path(tmp) / "clip2s.wav"
            wav12 = Path(tmp) / "full12s.wav"
            wav15 = Path(tmp) / "full15s.wav"
            for path, secs in ((wav2, 2), (wav12, 12), (wav15, 15)):
                with wave.open(str(path), "wb") as handle:
                    handle.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
                    handle.writeframes(b"\x00\x00" * 16000 * secs)

            calls: list[tuple[str, str]] = []

            class CountingEngine:
                name = "qwen-mlx"

                def transcribe(self, w, lang):
                    calls.append((Path(w).name, lang))
                    name = Path(w).name
                    secs = 12.0 if "12s" in name else (15.0 if "15s" in name else 2.0)
                    return [Segment(0.0, secs, f"lang={lang} dur={secs}")]

            url = "https://www.douyin.com/video/555666777"
            with patch("vs_core.pipeline.select_engine", return_value=CountingEngine()), \
                    patch("vs_core.pipeline.normalize_audio", side_effect=lambda s, src, dst: src):
                # 1. Partial 2s recording with unknown expected duration -> partial_recording (never complete)
                r1 = svc.import_media(
                    wav2, title="十钟教程", source_url=url,
                    ingest_method="browser_audio", persist_local_path=False,
                )
                self.assertEqual(r1["quality"], "partial_recording")
                self.assertFalse(r1["cached"])
                # Partial recording must NOT cause batch pre-parse dedup to skip the URL
                self.assertNotIn(url, svc.store.ingested_urls([url]))

                # 2. Complete 12s file for the same URL -> must NOT reuse 2s cache; replaces with complete!
                r2 = svc.import_media(
                    wav12, title="十钟教程", source_url=url,
                    ingest_method="browser_fast_import", persist_local_path=False,
                )
                self.assertFalse(r2["cached"])
                self.assertEqual(r2["quality"], "complete")
                self.assertAlmostEqual(r2["duration"], 12.0, delta=0.5)

                # 3. Same complete 12s video imported as persistent local file -> cache hit + backfills local_path!
                r2_local = svc.import_media(
                    wav12, title="十钟教程", source_url=url,
                    ingest_method="file", persist_local_path=True,
                )
                self.assertTrue(r2_local["cached"])
                self.assertEqual(svc.store.get_video("douyin:555666777")["local_path"], str(wav12.resolve()))

                # 4. Language changed to English -> must NOT reuse Chinese cache!
                r3 = svc.import_media(
                    wav15, title="十钟教程", source_url=url, language="en",
                    ingest_method="file", persist_local_path=True,
                )
                self.assertFalse(r3["cached"])
                self.assertEqual(r3["language"], "en")

            # ASR engine ran 3 times (2s, 12s zh, 15s en), not 1!
            self.assertEqual(len(calls), 3)

    def test_clip_start_offsets_timestamps_and_bilibili_p1_reconciliation(self):
        with TemporaryDirectory() as tmp, patch.dict(os.environ, service_env(tmp)):
            svc = VideoSeekService()
            wav = Path(tmp) / "clip.wav"
            with wave.open(str(wav), "wb") as handle:
                handle.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
                handle.writeframes(b"\x00\x00" * 16000 * 2)

            # Seed an existing multi-P Bilibili P1 video (BV1xx411c7mD_p1)
            svc.store.upsert_video(VideoRef(
                platform="bilibili", video_id="BV1xx411c7mD_p1",
                url="https://www.bilibili.com/video/BV1xx411c7mD?p=1", title="多P视频", duration=600.0,
            ))

            class FakeEngine:
                name = "qwen-mlx"

                def transcribe(self, w, lang):
                    return [Segment(0.0, 2.0, "从第五分钟开始录")]

            with patch("vs_core.pipeline.select_engine", return_value=FakeEngine()), \
                    patch("vs_core.pipeline.normalize_audio", side_effect=lambda s, src, dst: src):
                res = svc.import_media(
                    wav, title="多P视频", source_url="https://www.bilibili.com/video/BV1xx411c7mD",
                    ingest_method="browser_audio", persist_local_path=False,
                    expected_duration=600.0, clip_start=300.0,
                )
            self.assertEqual(res["key"], "bilibili:BV1xx411c7mD_p1")
            self.assertEqual(res["quality"], "partial_recording")
            segs = svc.store.get_segments("bilibili:BV1xx411c7mD_p1")
            self.assertEqual(len(segs), 1)
            self.assertAlmostEqual(segs[0].start, 300.0, delta=0.05)
            self.assertAlmostEqual(segs[0].end, 302.0, delta=0.05)

    def test_streaming_upload_pairing_approval_magic_check_and_revoke(self):
        with TemporaryDirectory() as tmp, patch.dict(os.environ, service_env(tmp)):
            svc = VideoSeekService()
            handler = type("BoundHandler", (AppHandler,), {
                "service": svc, "settings": svc.settings, "web_dir": Path(tmp),
                "sse_queues": [], "sse_lock": threading.Lock(),
                "pairing": PairingRegistry(svc.settings.data_dir),
            })
            server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{port}"
            try:
                with patch.object(svc, "capabilities", side_effect=AssertionError("unexpected ASR probe")):
                    with urllib.request.urlopen(base + "/api/pairing/status?brief=1", timeout=5) as response:
                        brief = json.load(response)
                    self.assertIn("pending", brief)
                    self.assertNotIn("asr_engine", brief)

                def post_json(path: str, payload: dict, extra_headers: dict | None = None):
                    raw = json.dumps(payload).encode("utf-8")
                    hdrs = {"Content-Type": "application/json", "Content-Length": str(len(raw))}
                    if extra_headers:
                        hdrs.update(extra_headers)
                    req = urllib.request.Request(f"{base}{path}", data=raw, headers=hdrs, method="POST")
                    with urllib.request.urlopen(req, timeout=5) as r:
                        return r.status, json.loads(r.read().decode("utf-8"))

                # 1. Status exposes ASR locality and zero paired clients
                with urllib.request.urlopen(f"{base}/api/pairing/status", timeout=5) as resp:
                    status_info = json.loads(resp.read().decode("utf-8"))
                self.assertIn(status_info["asr_locality"], {"local", "cloud", "off"})
                self.assertEqual(status_info["paired_clients"], 0)

                # 2. Extension requests 6-digit pairing code
                st_code, req_pair = post_json(
                    "/api/pairing/request",
                    {"client_name": "Test Clipper"},
                    {"Origin": "chrome-extension://abcdefghijklmnop"},
                )
                self.assertEqual(st_code, 201)
                self.assertEqual(len(req_pair["code"]), 6)

                # 3. Extension origin CANNOT self-approve! Must return 401
                with self.assertRaises(urllib.error.HTTPError) as ext_approve:
                    post_json(
                        "/api/pairing/approve",
                        {"code": req_pair["code"]},
                        {"Origin": "chrome-extension://abcdefghijklmnop"},
                    )
                self.assertEqual(ext_approve.exception.code, 401)

                # 4. Local Web UI / loopback approves the 6-digit code, then extension claims token
                st_ok, approved = post_json("/api/pairing/approve", {"code": req_pair["code"]})
                self.assertEqual(st_ok, 200)
                self.assertTrue(approved["client_id"])
                _, claimed = post_json(
                    "/api/pairing/claim",
                    {"challenge_id": req_pair["challenge_id"]},
                    {"Origin": "chrome-extension://abcdefghijklmnop"},
                )
                self.assertEqual(claimed["status"], "approved")
                token = claimed["token"]
                self.assertTrue(token)

                # 5. Missing token must return 401
                req_no_auth = urllib.request.Request(
                    f"{base}/api/ingest/upload", data=b"abc",
                    headers={"Content-Type": "audio/webm", "Content-Length": "3"}, method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as no_auth:
                    urllib.request.urlopen(req_no_auth, timeout=5)
                self.assertEqual(no_auth.exception.code, 401)

                # 6. Fake HTML/text disguised as .mp4 must fail magic-byte validation with 400
                fake_mp4 = b"<html><body>403 Forbidden</body></html>"
                req_bad_magic = urllib.request.Request(
                    f"{base}/api/ingest/upload",
                    data=fake_mp4,
                    headers={
                        "Content-Type": "video/mp4",
                        "Content-Length": str(len(fake_mp4)),
                        "X-VideoClue-Token": token,
                    },
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as bad_magic:
                    urllib.request.urlopen(req_bad_magic, timeout=5)
                self.assertEqual(bad_magic.exception.code, 400)

                # 7. Valid streaming upload with token creates job, preserves metadata & clip_start, cleans temp file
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
                            "X-VideoClue-Token": token,
                            "X-Video-Url": "https://www.xiaohongshu.com/explore/deadbeef1234",
                            "X-Video-Title": urllib.parse.quote("小红书测试"),
                            "X-Video-Author": urllib.parse.quote("作者甲"),
                            "X-Video-Platform": "xiaohongshu",
                            "X-Ingest-Method": "browser_audio",
                            "X-Expected-Duration": "120",
                            "X-Clip-Start": "15",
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
                self.assertEqual(video_row["local_path"], "")
                self.assertEqual(video_row["ingest_method"], "browser_audio")
                segs = svc.store.get_segments("xiaohongshu:deadbeef1234")
                self.assertAlmostEqual(segs[0].start, 15.0, delta=0.05)
                self.assertTrue(uploaded_paths)
                self.assertFalse(uploaded_paths[0].exists())

                # 8. Revoking client immediately invalidates its token (401)
                _, rev = post_json("/api/pairing/revoke", {"client_id": approved["client_id"]})
                self.assertEqual(rev["revoked"], 1)
                req_revoked = urllib.request.Request(
                    f"{base}/api/ingest/upload",
                    data=payload,
                    headers={
                        "Content-Type": "audio/wav",
                        "Content-Length": str(len(payload)),
                        "X-VideoClue-Token": token,
                    },
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as after_revoke:
                    urllib.request.urlopen(req_revoked, timeout=5)
                self.assertEqual(after_revoke.exception.code, 401)
            finally:
                server.shutdown()
                server.server_close()

    def test_major1_short_file_with_different_language_cannot_overwrite_complete_transcript(self):
        with TemporaryDirectory() as tmp, patch.dict(os.environ, service_env(tmp)):
            svc = VideoSeekService()
            wav12 = Path(tmp) / "full12s.wav"
            wav2 = Path(tmp) / "short2s.wav"
            for path, secs in ((wav12, 12), (wav2, 2)):
                with wave.open(str(path), "wb") as handle:
                    handle.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
                    handle.writeframes(b"\x00\x00" * 16000 * secs)

            class FakeEngine:
                name = "qwen-mlx"

                def transcribe(self, w, lang):
                    secs = 12.0 if "12s" in Path(w).name else 2.0
                    return [Segment(0.0, secs, f"content-{lang}-{secs}")]

            url = "https://www.douyin.com/video/1122334455"
            with patch("vs_core.pipeline.select_engine", return_value=FakeEngine()), \
                    patch("vs_core.pipeline.normalize_audio", side_effect=lambda s, src, dst: src):
                r1 = svc.import_media(wav12, title="完整教程", source_url=url, language="zh")
                self.assertEqual(r1["quality"], "complete")
                self.assertAlmostEqual(r1["duration"], 12.0, delta=0.5)

                # Different language + 2s media without force MUST NOT overwrite 12s complete transcript!
                with self.assertRaises(ValidationError) as ctx:
                    svc.import_media(wav2, title="完整教程", source_url=url, language="en", force=False)
                self.assertEqual(ctx.exception.context.get("reason"), "previous_transcript_kept")

                # Original 12s Chinese transcript remains intact
                row = svc.store.get_video("douyin:1122334455")
                self.assertAlmostEqual(row["duration"], 12.0, delta=0.5)
                segs = svc.store.get_segments("douyin:1122334455")
                self.assertIn("content-zh-12.0", segs[0].text)

                # Explicit force=True is still allowed
                r_force = svc.import_media(wav2, title="完整教程", source_url=url, language="en", force=True)
                self.assertEqual(r_force["language"], "en")

    def test_major2_partial_recording_never_skips_process_url_or_batch_and_9s_of_10s_upgrades(self):
        with TemporaryDirectory() as tmp, patch.dict(os.environ, service_env(tmp)):
            svc = VideoSeekService()
            wav2 = Path(tmp) / "rec2s.wav"
            wav9 = Path(tmp) / "rec9s.wav"
            wav10 = Path(tmp) / "full10s.wav"
            for path, secs in ((wav2, 2), (wav9, 9), (wav10, 10)):
                with wave.open(str(path), "wb") as handle:
                    handle.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
                    handle.writeframes(b"\x00\x00" * 16000 * secs)

            class FakeEngine:
                name = "qwen-mlx"

                def transcribe(self, w, lang):
                    n = Path(w).name
                    secs = 10.0 if "10s" in n else (9.0 if "9s" in n else 2.0)
                    return [Segment(0.0, secs, f"rec-{secs}")]

            url_a = "https://www.douyin.com/video/778899001"
            url_b = "https://www.douyin.com/video/778899002"
            with patch("vs_core.pipeline.select_engine", return_value=FakeEngine()), \
                    patch("vs_core.pipeline.normalize_audio", side_effect=lambda s, src, dst: src):
                # Part A: 2s partial_recording must NOT cause process_url or process_batch to skip!
                r_part = svc.import_media(
                    wav2, title="视频A", source_url=url_a,
                    ingest_method="browser_audio", persist_local_path=False,
                )
                self.assertEqual(r_part["quality"], "partial_recording")
                self.assertFalse(svc.store.has_complete_transcript("douyin:778899001"))

                class FakeAdapter:
                    name = "generic"

                    def parse(self, u):
                        vid = u.rsplit("/", 1)[-1]
                        v = VideoRef("douyin", vid, u, "视频A完整", duration=60.0)
                        return SimpleNamespace(videos=[v], collection_id="", collection_title="", total=1, selected=v)

                    def fetch_subtitle(self, v):
                        return ([Segment(0.0, 58.0, "完整平台字幕")], "zh")

                with patch("vs_core.pipeline.resolve", return_value=FakeAdapter()):
                    res_url = svc.process_url(url_a)
                self.assertEqual(len(res_url["skipped"]), 0)
                self.assertEqual(len(res_url["processed"]), 1)
                self.assertEqual(res_url["processed"][0]["quality"], "complete")

                # Same check via process_batch after a partial recording on url_b
                svc.import_media(
                    wav2, title="视频B", source_url=url_b,
                    ingest_method="browser_audio", persist_local_path=False,
                )
                with patch("vs_core.pipeline.resolve", return_value=FakeAdapter()):
                    res_batch = svc.process_batch([url_b])
                self.assertEqual(len(res_batch["skipped"]), 0)
                self.assertEqual(len(res_batch["processed"]), 1)

                # Part B: 9s browser_audio of expected 10s video -> partial_recording, upgraded by 10s full file!
                url_c = "https://www.douyin.com/video/778899003"
                r9 = svc.import_media(
                    wav9, title="视频C", source_url=url_c,
                    ingest_method="browser_audio", persist_local_path=False, expected_duration=10.0,
                )
                self.assertEqual(r9["quality"], "partial_recording")
                r10 = svc.import_media(
                    wav10, title="视频C", source_url=url_c,
                    ingest_method="file", persist_local_path=True, expected_duration=10.0,
                )
                self.assertFalse(r10["cached"])
                self.assertEqual(r10["quality"], "complete")
                self.assertAlmostEqual(svc.store.get_video("douyin:778899003")["audio_duration"], 10.0, delta=0.2)

    def test_major5_cancel_async_transcribe_job_never_writes_db_and_ends_cancelled(self):
        with TemporaryDirectory() as tmp, patch.dict(os.environ, service_env(tmp)):
            svc = VideoSeekService()
            wav = Path(tmp) / "long.wav"
            with wave.open(str(wav), "wb") as handle:
                handle.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
                handle.writeframes(b"\x00\x00" * 16000 * 3)

            entered = threading.Event()
            release = threading.Event()

            class BlockingEngine:
                name = "qwen-mlx"

                def transcribe(self, w, lang):
                    entered.set()
                    release.wait(timeout=5.0)
                    return [Segment(0.0, 3.0, "不应入库的转写结果")]

            url = "https://www.douyin.com/video/999000111"
            with patch("vs_core.pipeline.select_engine", return_value=BlockingEngine()), \
                    patch("vs_core.pipeline.normalize_audio", side_effect=lambda s, src, dst: src):
                job_id = svc.start_job(
                    "cancel-media",
                    lambda: svc.import_media(wav, title="取消测试", source_url=url),
                )
                self.assertTrue(entered.wait(timeout=5.0))
                cancel_resp = svc.cancel_job(job_id)
                self.assertTrue(cancel_resp["cancelling"])
                release.set()

                st = None
                for _ in range(100):
                    st = svc.get_job_result(job_id)
                    if st and st["status"] != "PROCESSING":
                        break
                    time.sleep(0.02)

            self.assertIsNotNone(st)
            self.assertEqual(st["status"], "CANCELLED")
            self.assertFalse(svc.store.has_transcript("douyin:999000111"))

    def test_round3_major1_same_generic_page_distinct_media_do_not_collide_but_same_media_dedups(self):
        with TemporaryDirectory() as tmp, patch.dict(os.environ, service_env(tmp)):
            svc = VideoSeekService()
            wav9 = Path(tmp) / "media_b_9s.wav"
            wav3 = Path(tmp) / "media_a_3s.wav"
            wav9_copy = Path(tmp) / "media_b_9s_reupload.wav"
            with wave.open(str(wav9), "wb") as handle:
                handle.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
                handle.writeframes(b"\x01\x00" * 16000 * 9)
            with wave.open(str(wav3), "wb") as handle:
                handle.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
                handle.writeframes(b"\x02\x00" * 16000 * 3)
            wav9_copy.write_bytes(wav9.read_bytes())

            class FakeEngine:
                name = "qwen-mlx"

                def transcribe(self, w, lang):
                    n = Path(w).name
                    if "3s" in n:
                        return [Segment(0.0, 3.0, "这是媒体A的三秒内容")]
                    return [Segment(0.0, 9.0, "这是媒体B的九秒内容")]

            page_url = "http://127.0.0.1:18080/course/lesson.html"
            with patch("vs_core.pipeline.select_engine", return_value=FakeEngine()), \
                    patch("vs_core.pipeline.normalize_audio", side_effect=lambda s, src, dst: src):
                with patch("vs_core.pipeline._probe_media_duration", return_value=9.0) as probe:
                    rb = svc.import_media(wav9, title="课程页", source_url=page_url, ingest_method="browser_fast_import", persist_local_path=False)
                    ra = svc.import_media(wav3, title="课程页", source_url=page_url, ingest_method="browser_fast_import", persist_local_path=False)
                    rb2 = svc.import_media(wav9_copy, title="课程页", source_url=page_url, ingest_method="browser_fast_import", persist_local_path=False)
                    probe.assert_called_once_with(svc.settings.ffmpeg_bin, wav9_copy.resolve())

            self.assertNotEqual(rb["key"], ra["key"])
            self.assertFalse(rb["cached"])
            self.assertFalse(ra["cached"])
            self.assertAlmostEqual(ra["duration"], 3.0, delta=0.2)
            self.assertEqual(svc.store.get_segments(ra["key"])[0].text, "这是媒体A的三秒内容")
            self.assertEqual(svc.store.get_segments(rb["key"])[0].text, "这是媒体B的九秒内容")
            self.assertEqual(svc.store.get_video(ra["key"])["url"], page_url)
            self.assertEqual(svc.store.get_video(rb["key"])["url"], page_url)
            # Re-uploading identical media B from a different temp path still hits cache/dedup!
            self.assertEqual(rb2["key"], rb["key"])
            self.assertTrue(rb2["cached"])

    def test_round3_major2_partial_recording_9s_cannot_overwrite_10s_or_12s_complete_transcript(self):
        with TemporaryDirectory() as tmp, patch.dict(os.environ, service_env(tmp)):
            svc = VideoSeekService()
            wav10 = Path(tmp) / "full10s.wav"
            wav12 = Path(tmp) / "full12s.wav"
            wav9 = Path(tmp) / "rec9s.wav"
            for path, secs in ((wav10, 10), (wav12, 12), (wav9, 9)):
                with wave.open(str(path), "wb") as handle:
                    handle.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
                    handle.writeframes(b"\x00\x00" * 16000 * secs)

            class FakeEngine:
                name = "qwen-mlx"

                def transcribe(self, w, lang):
                    n = Path(w).name
                    secs = 12.0 if "12s" in n else (10.0 if "10s" in n else 9.0)
                    return [Segment(0.0, secs, f"v-{lang}-{secs}")]

            with patch("vs_core.pipeline.select_engine", return_value=FakeEngine()), \
                    patch("vs_core.pipeline.normalize_audio", side_effect=lambda s, src, dst: src):
                # Case 1: 10s complete zh cannot be overwritten by 9s browser_audio en without force
                url10 = "https://www.douyin.com/video/30000010"
                r10 = svc.import_media(wav10, title="十秒完整", source_url=url10, language="zh", expected_duration=10.0)
                self.assertEqual(r10["quality"], "complete")
                with self.assertRaises(ValidationError) as ctx10:
                    svc.import_media(
                        wav9, title="十秒完整", source_url=url10, language="en",
                        ingest_method="browser_audio", expected_duration=10.0, force=False,
                    )
                self.assertEqual(ctx10.exception.context.get("reason"), "previous_transcript_kept")
                self.assertIn("v-zh-10.0", svc.store.get_segments("douyin:30000010")[0].text)

                # Case 2: 12s complete zh cannot be overwritten by 9s browser_audio en without force
                url12 = "https://www.douyin.com/video/30000012"
                r12 = svc.import_media(wav12, title="十二秒完整", source_url=url12, language="zh", expected_duration=12.0)
                self.assertEqual(r12["quality"], "complete")
                with self.assertRaises(ValidationError) as ctx12:
                    svc.import_media(
                        wav9, title="十二秒完整", source_url=url12, language="en",
                        ingest_method="browser_audio", expected_duration=12.0, force=False,
                    )
                self.assertEqual(ctx12.exception.context.get("reason"), "previous_transcript_kept")
                self.assertIn("v-zh-12.0", svc.store.get_segments("douyin:30000012")[0].text)

    def test_round3_major3_suspected_partial_file_is_not_complete_and_not_skipped(self):
        with TemporaryDirectory() as tmp, patch.dict(os.environ, service_env(tmp)):
            svc = VideoSeekService()
            wav2 = Path(tmp) / "short2s.wav"
            with wave.open(str(wav2), "wb") as handle:
                handle.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
                handle.writeframes(b"\x00\x00" * 16000 * 2)

            class FakeEngine:
                name = "qwen-mlx"

                def transcribe(self, w, lang):
                    return [Segment(0.0, 2.0, "只有前两秒")]

            url = "https://www.douyin.com/video/40000012"
            with patch("vs_core.pipeline.select_engine", return_value=FakeEngine()), \
                    patch("vs_core.pipeline.normalize_audio", side_effect=lambda s, src, dst: src):
                r = svc.import_media(wav2, title="残缺文件", source_url=url, ingest_method="file", expected_duration=12.0)

            self.assertEqual(r["quality"], "suspected_partial")
            self.assertFalse(svc.store.has_complete_transcript("douyin:40000012"))
            self.assertNotIn(url, svc.store.ingested_urls([url]))
            self.assertNotIn("douyin:40000012", svc.store.existing_keys(["douyin:40000012"]))

            class FullAdapter:
                name = "generic"

                def parse(self, u):
                    v = VideoRef("douyin", "40000012", u, "完整原视频", duration=12.0)
                    return SimpleNamespace(videos=[v], collection_id="", collection_title="", total=1, selected=v)

                def fetch_subtitle(self, v):
                    return ([Segment(0.0, 11.5, "完整十二秒字幕")], "zh")

            with patch("vs_core.pipeline.resolve", return_value=FullAdapter()):
                res = svc.process_url(url)
            self.assertEqual(len(res["skipped"]), 0)
            self.assertEqual(len(res["processed"]), 1)
            self.assertEqual(res["processed"][0]["quality"], "complete")
            self.assertTrue(svc.store.has_complete_transcript("douyin:40000012"))

    def test_round3_major4_cancel_process_url_async_mid_fetch_subtitle_never_writes_db(self):
        with TemporaryDirectory() as tmp, patch.dict(os.environ, service_env(tmp)):
            svc = VideoSeekService()
            entered = threading.Event()
            release = threading.Event()

            class BlockingSubtitleAdapter:
                name = "bilibili"

                def parse(self, u):
                    v = VideoRef("bilibili", "BV1subcancel1", u, "字幕取消测试", duration=60.0)
                    return SimpleNamespace(videos=[v], collection_id="", collection_title="", total=1, selected=v)

                def fetch_subtitle(self, v):
                    entered.set()
                    release.wait(timeout=5.0)
                    return ([Segment(0.0, 58.0, "取消后不应入库的平台字幕")], "zh")

            url = "https://www.bilibili.com/video/BV1subcancel1"
            with patch("vs_core.pipeline.resolve", return_value=BlockingSubtitleAdapter()):
                job_id = svc.process_url_async(url)
                self.assertTrue(entered.wait(timeout=5.0))
                cancel_resp = svc.cancel_job(job_id)
                self.assertTrue(cancel_resp["cancelling"])
                release.set()
                st = None
                for _ in range(100):
                    st = svc.get_job_result(job_id)
                    if st and st["status"] != "PROCESSING":
                        break
                    time.sleep(0.02)

            self.assertIsNotNone(st)
            self.assertEqual(st["status"], "CANCELLED")
            self.assertFalse(svc.store.has_transcript("bilibili:BV1subcancel1"))

    def test_repeat_collection_bulk_check_retries_partial_and_preserves_skips(self):
        with TemporaryDirectory() as tmp, patch.dict(os.environ, service_env(tmp)):
            svc = VideoSeekService()
            videos = [VideoRef("youtube", str(i), f"https://example.org/{i}", str(i), duration=10)
                      for i in range(3)]
            for v in videos:
                svc.store.save_transcript(v, [Segment(0, 2 if v is videos[1] else 10, "old")], "platform")
            svc.store.register_collection("abc", "youtube", "Course", "https://example.org", 3)
            svc.store.new_items("abc", [v.key for v in videos[:2]])
            with patch("vs_core.pipeline.resolve") as resolve:
                adapter = resolve.return_value
                adapter.name = "youtube"
                adapter.parse.return_value = SimpleNamespace(videos=videos, collection_id="abc",
                                                              collection_title="Course", total=3)
                adapter.fetch_subtitle.return_value = ([Segment(0, 10, "full")], "zh")
                result = svc.process_url("https://example.org")
                self.assertEqual([v["key"] for v in result["processed"]], [videos[1].key])
                self.assertEqual([v["key"] for v in result["skipped"]], [videos[2].key])
                with patch.object(svc.store, "has_complete_transcript", side_effect=AssertionError):
                    again = svc.process_url("https://example.org")
                    self.assertFalse(again["processed"] or again["errors"] or again["skipped"])
                self.assertEqual(len(svc.process_url("https://example.org", force=True)["processed"]), 3)

    def test_extension_js_syntax_and_lifecycle_suite(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available")
        root = Path(__file__).resolve().parent.parent
        js_files = [
            root / "extensions/videoclue-clipper/media_select.js",
            root / "extensions/videoclue-clipper/background.js",
            root / "extensions/videoclue-clipper/offscreen.js",
            root / "extensions/videoclue-clipper/popup.js",
            root / "web/app.js",
        ]
        for js in js_files:
            chk = subprocess.run([node, "--check", str(js)], capture_output=True, text=True, check=False)
            self.assertEqual(chk.returncode, 0, f"syntax check failed for {js}: {chk.stderr}")
        run = subprocess.run(
            [node, str(root / "tests/extension_lifecycle.js")],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(run.returncode, 0, f"extension lifecycle test failed: {run.stderr}\n{run.stdout}")

    def test_short_media_overwrite_guard_matrix(self):
        """Positive + negative matrix for bounded-tolerance short-media overwrite protection."""
        with TemporaryDirectory() as tmp, patch.dict(os.environ, service_env(tmp)):
            svc = VideoSeekService()

            # 1. Shorter normal file over complete transcript must be rejected without force:
            #    12s->9s, 10s->9s, 100s->85s, 3600s->3240s (60m -> 54m)
            for idx, (orig_dur, new_dur) in enumerate([(12.0, 9.0), (10.0, 9.0), (100.0, 85.0), (3600.0, 3240.0)]):
                vid = f"shortguard{idx}"
                ref = VideoRef("douyin", vid, f"https://www.douyin.com/video/{vid}", f"视频{idx}", duration=orig_dur, ingest_method="file")
                svc.store.save_transcript(ref, [Segment(0.0, orig_dur, f"完整稿-{orig_dur}")], "asr", "zh", audio_duration=orig_dur)
                self.assertEqual(svc.store.get_video(ref.key)["quality"], "complete")

                shorter_ref = VideoRef("douyin", vid, ref.url, ref.title, duration=new_dur, ingest_method="file")
                with self.assertRaises(ValidationError, msg=f"expected {orig_dur}s->{new_dur}s to be rejected") as ctx:
                    svc.store.save_transcript(shorter_ref, [Segment(0.0, new_dur, "短稿")], "asr", "en", audio_duration=new_dur, force=False)
                self.assertEqual(ctx.exception.context.get("reason"), "previous_transcript_kept")
                self.assertEqual(svc.store.get_segments(ref.key)[0].text, f"完整稿-{orig_dur}")

            # 2. Existing 12s platform subtitle (audio_duration=None) must reject 9s media without force
            plat_ref = VideoRef("bilibili", "BV1platguard1", "https://www.bilibili.com/video/BV1platguard1", "平台完整", duration=12.0)
            svc.store.save_transcript(plat_ref, [Segment(0.0, 11.8, "平台完整字幕")], "platform", "zh", audio_duration=None)
            self.assertEqual(svc.store.get_video(plat_ref.key)["quality"], "complete")
            with self.assertRaises(ValidationError) as plat_ctx:
                svc.store.save_transcript(
                    VideoRef("bilibili", "BV1platguard1", plat_ref.url, plat_ref.title, duration=9.0, ingest_method="file"),
                    [Segment(0.0, 9.0, "九秒文件")], "asr", "en", audio_duration=9.0, force=False,
                )
            self.assertEqual(plat_ctx.exception.context.get("reason"), "previous_transcript_kept")
            self.assertEqual(svc.store.get_segments(plat_ref.key)[0].text, "平台完整字幕")

            # 3. Same-length re-encode (10s -> 9.7s, within 5%/15s tolerance) & language switch (10s zh -> 10s en) MUST succeed
            reenc_ref = VideoRef("douyin", "reenc10", "https://www.douyin.com/video/reenc10", "重编码", duration=10.0, ingest_method="file")
            svc.store.save_transcript(reenc_ref, [Segment(0.0, 10.0, "中文原版")], "asr", "zh", audio_duration=10.0)
            svc.store.save_transcript(
                VideoRef("douyin", "reenc10", reenc_ref.url, reenc_ref.title, duration=9.7, ingest_method="file"),
                [Segment(0.0, 9.7, "同长度重编码")], "asr", "zh", audio_duration=9.7, force=False,
            )
            self.assertEqual(svc.store.get_segments(reenc_ref.key)[0].text, "同长度重编码")
            svc.store.save_transcript(
                VideoRef("douyin", "reenc10", reenc_ref.url, reenc_ref.title, duration=10.0, ingest_method="file"),
                [Segment(0.0, 10.0, "English full")], "asr", "en", audio_duration=10.0, force=False,
            )
            self.assertEqual(svc.store.get_segments(reenc_ref.key)[0].text, "English full")

            # 4. Partial recording (9s of 10s) -> complete (10s) upgrades cleanly without force
            up_ref = VideoRef("douyin", "upgrade10", "https://www.douyin.com/video/upgrade10", "升级", duration=10.0, ingest_method="browser_audio")
            svc.store.save_transcript(up_ref, [Segment(0.0, 9.0, "部分录音")], "asr", "zh", audio_duration=9.0)
            self.assertEqual(svc.store.get_video(up_ref.key)["quality"], "partial_recording")
            svc.store.save_transcript(
                VideoRef("douyin", "upgrade10", up_ref.url, up_ref.title, duration=10.0, ingest_method="file"),
                [Segment(0.0, 10.0, "完整升级稿")], "asr", "zh", audio_duration=10.0, force=False,
            )
            self.assertEqual(svc.store.get_video(up_ref.key)["quality"], "complete")
            self.assertEqual(svc.store.get_segments(up_ref.key)[0].text, "完整升级稿")

            # 5. Explicit force=True allows replacing 3600s with 3240s
            long_ref = VideoRef("douyin", "shortguard3", "https://www.douyin.com/video/shortguard3", "视频3", duration=3240.0, ingest_method="file")
            svc.store.save_transcript(long_ref, [Segment(0.0, 3240.0, "强制替换")], "asr", "en", audio_duration=3240.0, force=True)
            self.assertEqual(svc.store.get_segments(long_ref.key)[0].text, "强制替换")
