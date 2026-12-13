"""Tests for UP/channel discovery, filtered batch import, MCP tools, ASR update checks and multi-agent setup."""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

from vs_core.adapters.bilibili import BilibiliAdapter
from vs_core.adapters.youtube import YouTubeAdapter
from vs_core.asr_profiles import baseline_freshness, check_upstream_updates
from vs_core.config import load_settings
from vs_core.errors import AuthRequired, SourceError, SubtitleNotFound
from vs_core.http import HttpClient
from vs_core.models import Segment, VideoRef
from vs_core.pipeline import VideoSeekService
from tests.test_regression import ROOT, service_env


class DiscoveryAndBatchTests(unittest.TestCase):
    def test_bilibili_space_discover_and_filters(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, service_env(tmp)):
                svc = VideoSeekService()
                adapter = BilibiliAdapter(svc.settings, svc.client)
                payload = {
                    "code": 0,
                    "data": {
                        "page": {"count": 3},
                        "list": {
                            "vlist": [
                                {"bvid": "BV1aaaaaaaa1", "title": "宏观估值深析", "author": "测试UP",
                                 "length": "25:10", "created": 1767225600, "description": "深度讲宏观"},
                                {"bvid": "BV1aaaaaaaa2", "title": "直播切片3分钟", "author": "测试UP",
                                 "length": "03:00", "created": 1767225600, "description": "直播回放"},
                                {"bvid": "BV1aaaaaaaa3", "title": "去年旧视频", "author": "测试UP",
                                 "length": "20:00", "created": 1704067200, "description": "旧内容"},
                            ],
                        },
                    },
                }
                # Pre-ingest the first video to verify already_ingested detection
                svc.store.save_transcript(
                    VideoRef("bilibili", "BV1aaaaaaaa1", "https://www.bilibili.com/video/BV1aaaaaaaa1", "宏观估值深析"),
                    [Segment(0, 5, "低估值")], "platform", "zh",
                )
                with patch("vs_core.pipeline.resolve", return_value=adapter), \
                        patch.object(adapter, "_signed", side_effect=lambda p: p), \
                        patch.object(adapter.client, "get_json", return_value=payload):
                    result = svc.discover(
                        "https://space.bilibili.com/12345/video",
                        limit=10, since="2025-01-01", min_duration=600,
                    )
                self.assertEqual(result["platform"], "bilibili")
                self.assertEqual(result["collection_id"], "bili-space-12345")
                self.assertEqual(result["returned"], 1)
                self.assertEqual(result["videos"][0]["key"], "bilibili:BV1aaaaaaaa1")
                self.assertTrue(result["videos"][0]["already_ingested"])
                self.assertEqual(result["videos"][0]["author"], "测试UP")

    def test_youtube_channel_discover(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, service_env(tmp)):
                settings = load_settings()
                adapter = YouTubeAdapter(settings, HttpClient(settings))
                fake_out = "\n".join([
                    json.dumps({"id": "dQw4w9WgXcQ", "title": "Macro Talk", "duration": 1200,
                                "channel": "MacroLab", "upload_date": "20261001", "description": "Deep dive"}),
                    json.dumps({"id": "abc12345678", "title": "Short Clip", "duration": 90,
                                "channel": "MacroLab", "upload_date": "20261002", "description": "Clip"}),
                ])
                with patch("vs_core.adapters.youtube.ytdlp", return_value=fake_out) as mock_ytdlp:
                    parsed = adapter.discover("https://www.youtube.com/@MacroLab", limit=5)
                self.assertTrue(mock_ytdlp.call_args[0][1][-1].endswith("/videos"))
                self.assertEqual(len(parsed.videos), 2)
                self.assertEqual(parsed.videos[0].author, "MacroLab")
                self.assertEqual(parsed.videos[0].published_at, "2026-10-01")

    def test_process_batch_subtitle_only_and_collection_and_delete(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, service_env(tmp)):
                svc = VideoSeekService()

                class FakeAdapter:
                    name = "bilibili"

                    def parse(self, url):
                        vid = url.rsplit("/", 1)[-1]
                        from vs_core.adapters.base import ParsedSource
                        return ParsedSource([VideoRef("bilibili", vid, url, f"标题-{vid}")])

                    def fetch_subtitle(self, video):
                        if video.video_id == "BV2noSub0000":
                            raise SubtitleNotFound("no subs", key=video.key)
                        return [Segment(0, 5, f"{video.title} 字幕内容")], "zh"

                with patch("vs_core.pipeline.resolve", return_value=FakeAdapter()):
                    batch = svc.process_batch(
                        ["https://www.bilibili.com/video/BV1okSub0000",
                         "https://www.bilibili.com/video/BV2noSub0000"],
                        collection_title="筛选合集",
                        subtitle_only=True,
                    )
                self.assertEqual(len(batch["processed"]), 1)
                self.assertEqual(len(batch["skipped"]), 1)
                self.assertEqual(batch["errors"], [])
                self.assertTrue(batch["collection_id"].startswith("batch-"))
                self.assertEqual(len(svc.videos(batch["collection_id"])), 1)

                # Delete video and verify cleanup
                key = batch["processed"][0]["key"]
                self.assertEqual(svc.delete_video(key), {"key": key, "deleted": True})
                self.assertEqual(svc.videos(batch["collection_id"]), [])

    def test_job_result_persists_across_service_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, service_env(tmp)):
                svc1 = VideoSeekService()
                job_id = svc1.start_job("persist-test", lambda: {"processed": [{"key": "local:x"}], "errors": []})
                for _ in range(50):
                    res = svc1.get_job_result(job_id)
                    if res and res["status"] != "PROCESSING":
                        break
                    import time
                    time.sleep(0.02)
                self.assertEqual(res["status"], "READY")

                # New service instance (simulating process restart) can still read job result from SQLite
                svc2 = VideoSeekService()
                restored = svc2.get_job_result(job_id)
                self.assertIsNotNone(restored)
                self.assertEqual(restored["status"], "READY")
                self.assertTrue(restored.get("persisted"))
                self.assertEqual(restored["result"]["processed"][0]["key"], "local:x")

    def test_cancel_batch_job_and_bridge_tool_filtering(self):
        from vs_core.mcp_server import visible_tools

        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, service_env(tmp) | {"VS_LLM_MODE": "agent"}):
                svc = VideoSeekService()
                tool_names = {t["name"] for t in visible_tools(svc)}
                self.assertIn("discover_videos", tool_names)
                self.assertIn("cancel_job", tool_names)
                self.assertNotIn("summarize_video", tool_names)
                self.assertNotIn("batch_summarize", tool_names)
                self.assertNotIn("ask_video", tool_names)

                import threading
                started = threading.Event()
                proceed = threading.Event()

                class SlowAdapter:
                    name = "bilibili"

                    def parse(self, url):
                        from vs_core.adapters.base import ParsedSource
                        vid = url.rsplit("/", 1)[-1]
                        return ParsedSource([VideoRef("bilibili", vid, url, vid)])

                    def fetch_subtitle(self, video):
                        if video.video_id == "BV1cancel0002":
                            started.set()
                            proceed.wait(timeout=3)
                        return [Segment(0, 2, "字幕")], "zh"

                with patch("vs_core.pipeline.resolve", return_value=SlowAdapter()):
                    job_id = svc.process_batch_async([
                        "https://www.bilibili.com/video/BV1cancel0001",
                        "https://www.bilibili.com/video/BV1cancel0002",
                    ])
                    self.assertTrue(started.wait(timeout=3))
                    cancel_res = svc.cancel_job(job_id)
                    self.assertTrue(cancel_res["cancelling"])
                    proceed.set()
                    import time
                    for _ in range(250):
                        st = svc.get_job_result(job_id)
                        if st and st["status"] != "PROCESSING":
                            break
                        time.sleep(0.02)
                self.assertEqual(st["status"], "CANCELLED")
                self.assertEqual(st["result"]["errors"], [])
                self.assertEqual(len(st["result"]["processed"]), 1)
                self.assertTrue(st["result"]["cancelled"])

    def test_process_batch_selects_matching_bv_in_ugc_season(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, service_env(tmp)):
            svc = VideoSeekService()
            adapter = BilibiliAdapter(svc.settings, svc.client)
            view_payload = {
                "title": "目标充电视频", "duration": 780, "cid": 222,
                "owner": {"mid": 109187896, "name": "朝阳不吐不快"},
                "pubdate": 1767225600, "desc": "第二集简介", "is_upower_exclusive": True,
                "pages": [{"cid": 222, "part": "P1", "duration": 780}],
                "ugc_season": {
                    "id": 888, "title": "系列合集",
                    "sections": [{"episodes": [
                        {"bvid": "BV1season001", "cid": 111, "title": "第一集", "duration": 600},
                        {"bvid": "BV1season002", "cid": 0, "title": "目标充电视频", "duration": 0},
                    ]}],
                },
            }
            fetched: list[VideoRef] = []

            def fake_subtitle(video: VideoRef):
                fetched.append(video)
                return [Segment(0, 5, f"字幕-{video.video_id}")], "zh"

            with patch("vs_core.pipeline.resolve", return_value=adapter), \
                    patch.object(adapter, "_view", return_value=view_payload), \
                    patch.object(adapter, "fetch_subtitle", side_effect=fake_subtitle):
                batch = svc.process_batch(["https://www.bilibili.com/video/BV1season002"])
            self.assertEqual(batch["errors"], [])
            self.assertEqual(len(batch["processed"]), 1)
            self.assertEqual(batch["processed"][0]["key"], "bilibili:BV1season002")
            self.assertEqual(len(fetched), 1)
            self.assertEqual(fetched[0].video_id, "BV1season002")
            self.assertEqual(fetched[0].cid, "222")
            self.assertEqual(fetched[0].duration, 780.0)
            self.assertTrue(fetched[0].extra.get("is_charging"))

    def test_process_batch_handles_av_shortlink_and_multipart_in_ugc_season(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, service_env(tmp)):
            svc = VideoSeekService()
            adapter = BilibiliAdapter(svc.settings, svc.client)
            view_payload = {
                "bvid": "BV1season002", "title": "第二集多P", "duration": 900, "cid": 222,
                "owner": {"mid": 109187896, "name": "测试UP"},
                "pages": [
                    {"cid": 222, "part": "上篇", "duration": 600},
                    {"cid": 223, "part": "下篇", "duration": 300},
                ],
                "ugc_season": {
                    "id": 888, "title": "系列合集",
                    "sections": [{"episodes": [
                        {"bvid": "BV1season001", "cid": 111, "title": "第一集", "duration": 500},
                        {"bvid": "BV1season002", "cid": 222, "title": "第二集多P", "duration": 900},
                    ]}],
                },
            }

            with patch("vs_core.pipeline.resolve", return_value=adapter), \
                    patch.object(
                        adapter, "_follow_short",
                        side_effect=lambda u, t: "https://www.bilibili.com/video/BV1season002" if "b23.tv" in u else u,
                    ), \
                    patch.object(adapter, "_view", return_value=view_payload), \
                    patch.object(adapter, "fetch_subtitle", side_effect=lambda v: ([Segment(0, 3, v.video_id)], "zh")):
                av_res = svc.process_batch(["https://www.bilibili.com/video/av99999"], force=True)
                short_res = svc.process_batch(["https://b23.tv/xyz123"], force=True)
                p2_res = svc.process_batch(["https://www.bilibili.com/video/BV1season002?p=2"], force=True)
                bad_p = svc.process_batch(["https://www.bilibili.com/video/BV1season002?p=5"], force=True)

            self.assertEqual(av_res["processed"][0]["key"], "bilibili:BV1season002")
            self.assertEqual(short_res["processed"][0]["key"], "bilibili:BV1season002")
            self.assertEqual(p2_res["processed"][0]["key"], "bilibili:BV1season002_p2")
            self.assertEqual(svc.store.get_video("bilibili:BV1season002_p2")["cid"], "223")
            self.assertEqual(svc.store.get_video("bilibili:BV1season002_p2")["duration"], 300.0)
            self.assertEqual(bad_p["processed"], [])
            self.assertEqual(bad_p["errors"][0]["code"], "validation_error")

    def test_process_url_force_only_reprocesses_target_member_in_ugc_season(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, service_env(tmp)):
            svc = VideoSeekService()
            adapter = BilibiliAdapter(svc.settings, svc.client)
            view_payload = {
                "bvid": "BV1season002", "title": "第二集", "duration": 1200, "cid": 222,
                "owner": {"mid": 1, "name": "测试UP"},
                "pages": [{"cid": 222, "part": "P1", "duration": 1200}],
                "ugc_season": {
                    "id": 888, "title": "系列合集",
                    "sections": [{"episodes": [
                        {"bvid": "BV1season001", "cid": 111, "title": "第一集", "duration": 500},
                        {"bvid": "BV1season002", "cid": 222, "title": "第二集", "duration": 1200},
                    ]}],
                },
            }
            with patch("vs_core.pipeline.resolve", return_value=adapter), \
                    patch.object(adapter, "_view", return_value=view_payload), \
                    patch.object(adapter, "fetch_subtitle", side_effect=lambda v: ([Segment(0, 3, v.video_id)], "zh")):
                res = svc.process_url("https://www.bilibili.com/video/BV1season002", force=True)
            self.assertEqual(res["errors"], [])
            self.assertEqual([item["key"] for item in res["processed"]], ["bilibili:BV1season002"])
            # Total video duration (1200s) must not be overwritten by last cue end (3s)
            self.assertEqual(svc.store.get_video("bilibili:BV1season002")["duration"], 1200.0)
            # Re-saving with unknown duration=0 still preserves stored total duration
            svc.store.save_transcript(
                VideoRef("bilibili", "BV1season002", "https://www.bilibili.com/video/BV1season002", "第二集", duration=0.0),
                [Segment(0, 3, "短字幕")], "platform", "zh",
            )
            self.assertEqual(svc.store.get_video("bilibili:BV1season002")["duration"], 1200.0)

    def test_process_url_without_force_imports_requested_part_and_preserves_legacy_av_key(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, service_env(tmp)):
            svc = VideoSeekService()
            adapter = BilibiliAdapter(svc.settings, svc.client)
            season_multipart = {
                "bvid": "BV1season002", "title": "第二集多P", "duration": 900, "cid": 222,
                "owner": {"mid": 1, "name": "测试UP"},
                "pages": [
                    {"cid": 222, "part": "上篇", "duration": 600},
                    {"cid": 223, "part": "下篇", "duration": 300},
                ],
                "ugc_season": {
                    "id": 888, "title": "系列合集",
                    "sections": [{"episodes": [
                        {"bvid": "BV1season001", "cid": 111, "title": "第一集", "duration": 500},
                        {"bvid": "BV1season002", "cid": 222, "title": "第二集多P", "duration": 900},
                    ]}],
                },
            }
            with patch("vs_core.pipeline.resolve", return_value=adapter), \
                    patch.object(adapter, "_view", return_value=season_multipart), \
                    patch.object(adapter, "fetch_subtitle", side_effect=lambda v: ([Segment(0, 3, v.video_id)], "zh")):
                res = svc.process_url("https://www.bilibili.com/video/BV1season002?p=2")
            self.assertEqual(res["errors"], [])
            self.assertEqual([item["key"] for item in res["processed"]], ["bilibili:BV1season002_p2"])
            self.assertEqual([v["key"] for v in svc.videos()], ["bilibili:BV1season002_p2"])

            # Legacy av key in DB must not duplicate into a second BV row
            svc.store.save_transcript(
                VideoRef("bilibili", "av99999", "https://www.bilibili.com/video/av99999?p=1", "旧视频", duration=100.0),
                [Segment(0, 95, "旧字幕")], "platform", "zh",
            )
            av_view = {
                "bvid": "BV1legacy001", "title": "旧视频", "duration": 100, "cid": 333,
                "owner": {"mid": 1, "name": "测试UP"},
                "pages": [{"cid": 333, "part": "P1", "duration": 100}],
            }
            with patch("vs_core.pipeline.resolve", return_value=adapter), \
                    patch.object(adapter, "_view", return_value=av_view):
                av_res = svc.process_url("https://www.bilibili.com/video/av99999")
            self.assertEqual(av_res["processed"], [])
            self.assertEqual(av_res["skipped"][0]["key"], "bilibili:av99999")
            self.assertEqual(sorted(v["key"] for v in svc.videos()), ["bilibili:BV1season002_p2", "bilibili:av99999"])

    def test_bilibili_nonzero_api_code_raises_typed_source_error(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, service_env(tmp)):
            svc = VideoSeekService()
            adapter = BilibiliAdapter(svc.settings, svc.client)
            with patch.object(adapter, "_signed", side_effect=lambda p: p), \
                    patch.object(adapter.client, "get_json", return_value={"code": -352, "message": "风控校验失败"}):
                with self.assertRaises(SourceError) as space_ctx:
                    adapter.discover("https://space.bilibili.com/109187896/video", limit=5)
                err = space_ctx.exception.as_dict()
                self.assertEqual(err["code"], "source_error")
                self.assertEqual(err["upstream_code"], -352)
                self.assertEqual(err["upstream_message"], "风控校验失败")
                self.assertIn("VS_BILI_SESSDATA", err["message"])

                with self.assertRaises(SourceError) as view_ctx:
                    adapter.parse("https://www.bilibili.com/video/BV1uyCWzkEz5")
                verr = view_ctx.exception.as_dict()
                self.assertEqual(verr["code"], "source_error")
                self.assertEqual(verr["upstream_code"], -352)

    def test_bili_qr_login_saves_cookies_and_hot_reloads_auth(self):
        from vs_core.bili_auth import poll_qr_login, start_qr_login
        from vs_core.mcp_server import visible_tools

        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, service_env(tmp)):
            svc = VideoSeekService()
            self.assertFalse(svc.settings.has_bili_auth)
            tool_names = {t["name"] for t in visible_tools(svc)}
            self.assertIn("start_bili_login", tool_names)
            self.assertIn("poll_bili_login", tool_names)

            gen_payload = json.dumps({
                "code": 0,
                "data": {
                    "url": "https://passport.bilibili.com/h5-app/passport/login/scan?navhide=1&qrcode_key=abc123def456",
                    "qrcode_key": "abc123def456",
                },
            }).encode("utf-8")

            class FakeResp(io.BytesIO):
                def __enter__(self):
                    return self

                def __exit__(self, *_):
                    return False

            with patch("vs_core.bili_auth.urllib.request.urlopen", return_value=FakeResp(gen_payload)):
                started = start_qr_login(svc.settings)
            self.assertEqual(started["qrcode_key"], "abc123def456")
            qr_img = Path(started["qr_image"])
            self.assertTrue(qr_img.is_file())
            self.assertTrue(qr_img.read_bytes().startswith(b"\x89PNG\r\n\x1a\n"))
            self.assertIn("█", started["qr_ascii"])

            poll_responses = [
                {"code": 0, "data": {"code": 86101, "message": "未扫码"}},
                {"code": 0, "data": {"code": 86090, "message": "已扫码"}},
                {"code": 0, "data": {
                    "code": 0,
                    "url": "https://passport.biligame.com/x/passport-login/web/crossDomain"
                           "?DedeUserID=888999&SESSDATA=secret_sess_val&bili_jct=csrf_val&Expires=1893456000",
                }},
            ]

            class FakeOpener:
                def open(self, req, timeout=15):
                    return FakeResp(json.dumps(poll_responses.pop(0)).encode("utf-8"))

            with patch("vs_core.bili_auth.urllib.request.build_opener", return_value=FakeOpener()):
                r1 = poll_qr_login(svc.settings, "abc123def456", wait_seconds=0)
                r2 = poll_qr_login(svc.settings, "abc123def456", wait_seconds=0)
                r3 = poll_qr_login(svc.settings, "abc123def456", wait_seconds=0)

            self.assertEqual(r1["status"], "waiting")
            self.assertEqual(r2["status"], "scanned")
            self.assertTrue(r3["active"])
            self.assertEqual(r3["status"], "confirmed")
            self.assertTrue(r3["authenticated"])
            self.assertEqual(r3["uid"], "888999")
            # Raw credential must never appear in tool output
            self.assertNotIn("secret_sess_val", json.dumps(r3))
            # Temporary QR PNG removed on completion
            self.assertFalse(qr_img.exists())
            # Hot-reloaded immediately on the existing VideoSeekService instance
            self.assertTrue(svc.settings.has_bili_auth)
            hdr = svc.settings.bili_cookie_header()
            self.assertIn("SESSDATA=secret_sess_val", hdr)
            self.assertIn("bili_jct=csrf_val", hdr)

            external = Path(tmp) / "external.txt"
            external.write_bytes(b"keep external cookies")
            poll_responses.append({"code": 0, "data": {"code": 0, "url":
                                   "https://passport.bilibili.com/?SESSDATA=another_session"}})
            with patch.dict(os.environ, {"VS_BILI_COOKIES_FILE": str(external)}), \
                    patch("vs_core.bili_auth.urllib.request.build_opener", return_value=FakeOpener()):
                confirmed = poll_qr_login(VideoSeekService().settings, "next", wait_seconds=0)
            self.assertFalse(confirmed["active"])
            self.assertEqual(external.read_bytes(), b"keep external cookies")
            self.assertIn("DedeUserID=888999", hdr)


class ASRUpdateAndMultiAgentTests(unittest.TestCase):
    def test_baseline_freshness_and_upstream_update_check(self):
        fresh = baseline_freshness(date(2026, 11, 25))
        self.assertFalse(fresh["review_due"])
        stale = baseline_freshness(date(2027, 1, 10))
        self.assertTrue(stale["review_due"])

        fake_resp = io.BytesIO(json.dumps({
            "tag_name": "v0.9.0", "published_at": "2026-12-01T00:00:00Z",
            "html_url": "https://github.com/example/releases/tag/v0.9.0",
        }).encode("utf-8"))

        class Ctx:
            def __enter__(self):
                return fake_resp

            def __exit__(self, *_):
                return False

        def fake_open(*_args, **_kwargs):
            fake_resp.seek(0)
            return Ctx()

        with patch("vs_core.asr_profiles.urllib.request.urlopen", side_effect=fake_open):
            report = check_upstream_updates(timeout=2)
        self.assertGreaterEqual(report["updates_found"], 1)
        self.assertTrue(report["components"]["mlx_audio"]["has_update"])
        self.assertEqual(report["components"]["mlx_audio"]["latest"], "v0.9.0")

    def test_multi_agent_setup_print_config(self):
        for client, expected_mode in (
            ("workbuddy", "workbuddy"),
            ("antigravity", "agent"),
            ("claude-code", "agent"),
            ("dsh", "agent"),
            ("generic", "agent"),
        ):
            proc = subprocess.run(
                [sys.executable, str(ROOT / "workbuddy_setup.py"), "--client", client, "--print-config"],
                capture_output=True, text=True, encoding="utf-8", timeout=10, check=True,
            )
            self.assertIn("videoclue", proc.stdout)
            self.assertIn("workbuddy_launch.py", proc.stdout)
            self.assertIn(f'"VS_LLM_MODE": "{expected_mode}"', proc.stdout)
        codex = subprocess.run(
            [sys.executable, str(ROOT / "workbuddy_setup.py"), "--client", "codex", "--print-config"],
            capture_output=True, text=True, encoding="utf-8", timeout=10, check=True,
        )
        self.assertIn("[mcp_servers.videoclue]", codex.stdout)
        self.assertIn('VS_LLM_MODE = "agent"', codex.stdout)

    def test_agent_and_bridge_llm_mode_aliases(self):
        with tempfile.TemporaryDirectory() as tmp:
            for mode in ("agent", "bridge", "workbuddy"):
                with patch.dict(os.environ, service_env(tmp) | {"VS_LLM_MODE": mode}):
                    settings = load_settings()
                    self.assertTrue(settings.is_bridge_llm)
                    self.assertTrue(settings.has_llm)

    def test_generic_ytdlp_adapter_parse_and_discover(self):
        from vs_core.adapters.generic import GenericAdapter

        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, service_env(tmp)):
                settings = load_settings()
                adapter = GenericAdapter(settings, HttpClient(settings))
                meta = json.dumps({
                    "extractor_key": "Douyin", "id": "74123456",
                    "title": "抖音测试视频", "duration": 42,
                    "uploader": "测试作者", "upload_date": "20261120",
                    "webpage_url": "https://www.douyin.com/video/74123456",
                })
                with patch("vs_core.adapters.generic.ytdlp", return_value=meta):
                    parsed = adapter.parse("https://www.douyin.com/video/74123456")
                self.assertEqual(len(parsed.videos), 1)
                self.assertEqual(parsed.videos[0].key, "douyin:74123456")
                self.assertEqual(parsed.videos[0].author, "测试作者")
                self.assertEqual(parsed.videos[0].published_at, "2026-11-20")

    def test_markdown_export_clickable_timestamps(self):
        from vs_core.subtitles import to_md

        segs = [Segment(73.0, 80.0, "低估值不等于马上就会涨")]
        bili_md = to_md("B站测试", segs, video_url="https://www.bilibili.com/video/BV1xx411c7mD?p=2")
        self.assertIn("[**01:13**](https://www.bilibili.com/video/BV1xx411c7mD?p=2&t=73)", bili_md)
        yt_md = to_md("YT测试", segs, video_url="https://www.youtube.com/watch?v=dQw4w9WgXcQ")
        self.assertIn("[**01:13**](https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=73s)", yt_md)
        local_md = to_md("本地测试", segs, video_url="file:///tmp/demo.mp4")
        self.assertIn("- **01:13** 低估值不等于马上就会涨", local_md)

    def test_capture_frame_local_video(self):
        import shutil
        if not shutil.which("ffmpeg"):
            self.skipTest("ffmpeg required")
        with tempfile.TemporaryDirectory() as tmp:
            mp4 = Path(tmp) / "sample.mp4"
            subprocess.run([
                shutil.which("ffmpeg"), "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
                "-f", "lavfi", "-i", "color=c=blue:s=160x90:d=1", "-pix_fmt", "yuv420p", str(mp4),
            ], check=True, timeout=15)
            with patch.dict(os.environ, service_env(tmp)):
                svc = VideoSeekService()
                res = svc.capture_frame(str(mp4), 0.5)
                self.assertTrue(Path(res["file"]).is_file())
                self.assertGreater(res["bytes"], 0)
                self.assertEqual(res["label"], "00:00")

                # Chinese filenames & sub-second captures must not collide
                mp4_a = Path(tmp) / "甲.mp4"
                mp4_b = Path(tmp) / "乙.mp4"
                shutil.copyfile(mp4, mp4_a)
                shutil.copyfile(mp4, mp4_b)
                r1 = svc.capture_frame(str(mp4_a), 0.1)
                r2 = svc.capture_frame(str(mp4_b), 0.2)
                r3 = svc.capture_frame(str(mp4_a), 0.2)
                self.assertEqual(len({r1["file"], r2["file"], r3["file"]}), 3)
                for item in (r1, r2, r3):
                    self.assertTrue(Path(item["file"]).is_file())

    def test_cli_batch_import_all_failed_exits_nonzero(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = os.environ | service_env(tmp)
            proc = subprocess.run(
                [sys.executable, "-m", "vs_core", "batch-import", "ftp://invalid.example/nope"],
                cwd=ROOT, env=env, capture_output=True, text=True, encoding="utf-8", timeout=15,
            )
            self.assertEqual(proc.returncode, 1)
            payload = json.loads(proc.stdout)
            self.assertEqual(payload["processed"], [])
            self.assertEqual(payload["errors"][0]["code"], "unsupported_url")

    def test_interrupted_processing_job_becomes_terminal_failed_after_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, service_env(tmp)):
                svc1 = VideoSeekService()
                svc1.store.set_job("zombie-1", "batch", "BATCH", "PROCESSING", "step 1/3", owner_pid=999999)
                svc2 = VideoSeekService()
                res = svc2.get_job_result("zombie-1")
                self.assertEqual(res["status"], "FAILED")
                self.assertEqual(res["error"]["code"], "interrupted")
                # Read-only status query must not mutate persisted row
                self.assertEqual(svc2.store.get_job("zombie-1")["status"], "PROCESSING")

    def test_other_live_process_query_keeps_processing_status_without_overwriting(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = os.environ | service_env(tmp)
            with patch.dict(os.environ, service_env(tmp)):
                svc = VideoSeekService()
                svc.store.set_job("live-1", "batch", "BATCH", "PROCESSING", "running", owner_pid=os.getpid())
                probe = subprocess.run(
                    [sys.executable, "-c",
                     "import json; from vs_core.pipeline import VideoSeekService; "
                     "print(json.dumps(VideoSeekService().get_job_result('live-1')))"],
                    cwd=ROOT, env=env, capture_output=True, text=True, encoding="utf-8", timeout=10, check=True,
                )
                other_view = json.loads(probe.stdout.strip().splitlines()[-1])
                self.assertEqual(other_view["status"], "PROCESSING")
                self.assertIsNone(other_view["error"])
                self.assertEqual(other_view["owner_pid"], os.getpid())
                self.assertEqual(svc.store.get_job("live-1")["status"], "PROCESSING")

    def test_store_reports_real_unicode61_tokenizer_on_legacy_db(self):
        import sqlite3
        from vs_core.store import Store

        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "legacy.db"
            conn = sqlite3.connect(db)
            conn.execute(
                "CREATE VIRTUAL TABLE segments_fts "
                "USING fts5(text, video_key UNINDEXED, start UNINDEXED, tokenize='unicode61')"
            )
            conn.commit()
            conn.close()

            store = Store(db)
            self.assertTrue(store.fts_enabled)
            self.assertEqual(store.fts_tokenizer, "unicode61")
            self.assertEqual(store.stats()["fts_tokenizer"], "unicode61")

    def test_bilibili_cookies_file_charging_flag_and_preview_guard(self):
        import wave

        with tempfile.TemporaryDirectory() as tmp:
            cookies = Path(tmp) / "bili_cookies.txt"
            cookies.write_text(
                "# Netscape HTTP Cookie File\n"
                "#HttpOnly_.bilibili.com\tTRUE\t/\tTRUE\t0\tSESSDATA\tfull-sess\n"
                ".bilibili.com\tTRUE\t/\tFALSE\t0\tDedeUserID\t12345\n"
                ".bilibili.com\tTRUE\t/\tFALSE\t0\tbili_jct\tcsrf999\n"
                ".other.com\tTRUE\t/\tFALSE\t0\tIGNORED\tbad\n",
                encoding="utf-8",
            )
            with patch.dict(os.environ, service_env(tmp) | {"VS_BILI_COOKIES_FILE": str(cookies)}):
                svc = VideoSeekService()
                self.assertTrue(svc.settings.has_bili_auth)
                hdr = svc.settings.bili_cookie_header()
                self.assertIn("SESSDATA=full-sess", hdr)
                self.assertIn("DedeUserID=12345", hdr)
                self.assertIn("bili_jct=csrf999", hdr)
                self.assertNotIn("IGNORED", hdr)

                # Preview-clip truncation guard: 20-minute video returning 10-second WAV must raise AuthRequired
                adapter = BilibiliAdapter(svc.settings, svc.client)
                short_wav = Path(tmp) / "preview.wav"
                with wave.open(str(short_wav), "wb") as w:
                    w.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
                    w.writeframes(b"\x00\x00" * 16000 * 10)  # 10s
                ref = VideoRef("bilibili", "BV1charge0001", "https://www.bilibili.com/video/BV1charge0001",
                               "充电长视频", duration=1200.0)
                original_cookies = cookies.read_bytes()
                used_copies = []

                def rewrite_cookie_jar(*args, cookies_file, **kwargs):
                    self.assertNotEqual(cookies_file, cookies)
                    self.assertEqual(cookies_file.read_bytes(), original_cookies)
                    used_copies.append(cookies_file)
                    cookies_file.write_text("yt-dlp rewrote its cookie jar", encoding="utf-8")
                    return short_wav

                with patch("vs_core.adapters.bilibili.download_audio", side_effect=rewrite_cookie_jar):
                    with self.assertRaises(AuthRequired) as ctx:
                        adapter.fetch_audio(ref, short_wav)
                    self.assertEqual(ctx.exception.context.get("reason"), "preview_only")

                def failed_subtitle(*args, **kwargs):
                    rewrite_cookie_jar(*args, **kwargs)
                    raise SourceError("subtitle unavailable")

                with patch("vs_core.adapters.bilibili.fetch_subtitle_files", side_effect=failed_subtitle):
                    with self.assertRaises(SubtitleNotFound):
                        adapter._fetch_subtitle_via_ytdlp(ref)
                self.assertEqual(cookies.read_bytes(), original_cookies)
                self.assertEqual(len(set(used_copies)), 2)
                self.assertTrue(all(not path.exists() for path in used_copies))

                # Charging flag surfaced in discover()
                payload = {
                    "code": 0,
                    "data": {
                        "page": {"count": 1},
                        "list": {"vlist": [{
                            "bvid": "BV1charge0002", "title": "充电专属分析", "author": "测试UP",
                            "length": "20:00", "created": 1767225600, "description": "专属内容",
                            "is_charging_arc": True,
                        }]},
                    },
                }
                with patch("vs_core.pipeline.resolve", return_value=adapter), \
                        patch.object(adapter, "_signed", side_effect=lambda p: p), \
                        patch.object(adapter.client, "get_json", return_value=payload):
                    found = svc.discover("https://space.bilibili.com/12345/video", limit=5)
                self.assertTrue(found["videos"][0]["is_charging"])

    def test_bilibili_preview_guard_uses_duration_of_requested_part(self):
        import wave

        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, service_env(tmp)):
            svc = VideoSeekService()
            adapter = BilibiliAdapter(svc.settings, svc.client)
            wav = Path(tmp) / "part.wav"
            with wave.open(str(wav), "wb") as handle:
                handle.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
                handle.writeframes(b"\0\0" * 8000 * 20)
            url = "https://www.bilibili.com/video/BV1aaaaaaaa1?p=2"
            part = {"cid": 2, "part": "P2"}
            payload = {"title": "合集", "duration": 1200, "pages": [{"cid": 1}, part]}
            with patch.object(adapter, "_view", return_value=payload), \
                    patch("vs_core.adapters.bilibili.download_audio", return_value=wav):
                ref = adapter.parse(url).videos[0]
                self.assertEqual(ref.duration, 0)
                self.assertEqual(adapter.fetch_audio(ref, wav), wav)
                part["duration"] = 600
                ref = adapter.parse(url).videos[0]
                self.assertEqual(ref.duration, 600)
                with self.assertRaises(AuthRequired):
                    adapter.fetch_audio(ref, wav)


if __name__ == "__main__":
    unittest.main()
