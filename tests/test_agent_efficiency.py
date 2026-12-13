"""Offline contracts shared by CLI, Web and MCP."""
import os
import tempfile
import time
import unittest
from unittest.mock import patch

from tests.test_regression import service_env
from vs_core.errors import ValidationError
from vs_core.mcp_server import _call
from vs_core.models import Segment, VideoRef
from vs_core.pipeline import VideoSeekService, result_status


class AgentEfficiencyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, service_env(tmp.name))
        env.start()
        self.addCleanup(env.stop)
        self.service = VideoSeekService()
        self.store = self.service.store
        self.video = VideoRef("bilibili", "BV1season002", "https://www.bilibili.com/video/BV1season002",
                              "第二集", duration=100, author="作者", collection_id="series")
        self.cues = [Segment(0, 10, "前文"), Segment(10, 15, "铜价上涨"),
                     Segment(15, 20, "铜价下跌"), Segment(90, 99, "100%_完成")]
        self.store.save_transcript(self.video, self.cues, "platform")

    def test_failed_batch_reopens_with_details(self):
        job = self.service.process_batch_async(["ftp://invalid/one", "ftp://invalid/two"])
        for _ in range(250):
            result = self.service.get_job_result(job)
            if result["status"] != "PROCESSING":
                break
            time.sleep(0.02)
        self.assertEqual(result["status"], "FAILED")
        self.assertEqual(result["error"]["stage"], "resolve")
        self.assertFalse(result["error"]["retryable"])
        saved = VideoSeekService().get_job_result(job)
        self.assertEqual(saved["status"], "FAILED")
        self.assertEqual(len(saved["result"]["errors"]), 2)
        self.assertEqual(result_status({"skipped": [1]}), "READY")
        self.assertEqual(result_status({"processed": [1], "errors": [2]}), "PARTIAL")
        self.assertEqual(result_status({"cancelled": True, "errors": [2]}), "CANCELLED")

    def test_range_before_pagination(self):
        args = dict(key=self.video.key, start_seconds=10, end_seconds=20, limit=1, compact=True)
        first = _call("get_subtitles", args, self.service)
        self.assertNotIn("groups", first)
        self.assertEqual(first["segments"][0]["start"], 10)
        second = _call("get_subtitles", dict(args, offset=first["next_offset"]), self.service)
        self.assertEqual(second["segments"][0]["start"], 15)
        self.assertIsNone(second["next_offset"])
        self.assertEqual(len(self.service.subtitles(self.video.key, start_seconds=9, end_seconds=11)["segments"]), 2)
        for start in [-1, 20, float("nan")]:
            with self.assertRaises(ValidationError):
                self.service.subtitles(self.video.key, start_seconds=start, end_seconds=20)

    def test_literal_and_expansion(self):
        for fts in [self.store.fts_enabled, False]:
            self.store.fts_enabled = fts
            self.assertEqual(self.service.search("铜价大涨", mode="exact"), [])
            self.assertEqual(self.service.search("铜价大涨")[0]["match_type"], "expanded")
            self.assertEqual(len(self.service.search("100%_", mode="exact")), 1)
            self.assertEqual(len(self.service.search("铜价上涨")), 1)
            self.assertEqual(self.service.search("铜价", "other"), [])
            self.assertEqual(self.service.search("%%", mode="fuzzy"), [])

    def test_merged_context(self):
        args = dict(query="铜价", context_seconds=3, compact=True)
        hits = _call("search_subtitles", args, self.service)["hits"]
        self.assertEqual(len(hits), 2)
        self.assertNotIn("snip", hits[0])
        self.assertEqual(len(hits[0]["context"]), 3)
        self.assertEqual(hits[1]["context_ref"], hits[0]["context_id"])
        self.assertNotIn("context", hits[1])

    def test_unknown_duration_does_not_become_an_estimate_on_resave(self):
        video = VideoRef("bilibili", "unknown", "https://example.org/unknown", "未知")
        self.store.save_transcript(video, self.cues, "platform")
        self.store.save_transcript(video, [Segment(0, 2, "新字幕")], "asr")
        self.assertEqual(self.store.get_video(video.key)["quality"], "unknown")

    def test_coverage_guard_is_atomic(self):
        self.store.save_summary(self.video.key, "balanced", "旧摘要")
        short = [Segment(0, 8, "短片")]
        with self.assertRaises(ValidationError):
            self.store.save_transcript(self.video, short, "asr")
        self.assertEqual(self.store.get_summary(self.video.key, "balanced"), "旧摘要")
        self.assertEqual(len(self.service.search("铜价")), 2)
        self.store.save_transcript(self.video, short, "asr", force=True, audio_duration=10)
        video = self.store.get_video(self.video.key)
        self.assertEqual(video["quality"], "suspected_partial")
        self.assertAlmostEqual(video["coverage"], 0.08)
        self.assertEqual(self.service.search("铜价"), [])

    def test_export_selectors_and_order(self):
        other = VideoRef("local", "extra", "file:///extra", "附录", author="作者")
        self.store.save_transcript(other, [Segment(3601, 3602, "长视频")], "local")
        result = _call("export_subtitles", {"author": "作者"}, self.service)
        self.assertIn("01:00:01", result["content"])
        self.assertIn("platform", result["content"])
        text, _ = self.service.export(fmt="md", collection_id="series")
        self.assertNotIn("附录", text)
        text, _ = self.service.export(fmt="md", keys=[other.key, self.video.key, other.key])
        self.assertLess(text.index("附录"), text.index("第二集"))
        self.assertEqual(text.count("长视频"), 1)
        with self.assertRaises(ValidationError):
            self.service.export(self.video.key, "md", author="作者")

    def test_single_video_and_explicit_season(self):
        from vs_core.adapters.bilibili import BilibiliAdapter

        adapter = BilibiliAdapter(self.service.settings, self.service.client)
        data = {"bvid": self.video.video_id, "cid": 2, "duration": 100,
                "ugc_season": {"id": 55, "sections": [{"episodes": [
                    {"bvid": "BV1season001", "cid": 1}, {"bvid": self.video.video_id, "cid": 2},
                ]}]}}
        with patch("vs_core.pipeline.resolve", return_value=adapter), \
                patch.object(adapter, "_view", return_value=data), \
                patch.object(adapter, "fetch_subtitle", return_value=(self.cues, "zh")) as fetch:
            result = self.service.process_url(self.video.url)
            self.assertEqual(result["requested"], 1)
            self.assertEqual(result["skipped"][0]["key"], self.video.key)
            fetch.assert_not_called()
            season = self.service.process_url(self.video.url + "?season_id=55", force=True)
            self.assertEqual(len(season["processed"]), 2)

    def test_cached_url_skips_resolution(self):
        with patch("vs_core.pipeline.resolve") as resolve:
            batch = self.service.process_batch([self.video.url], collection_title="选集")
            resolve.assert_not_called()
        self.assertEqual(batch["skipped"][0]["key"], self.video.key)
        self.assertEqual(self.service.videos(batch["collection_id"])[0]["key"], self.video.key)
