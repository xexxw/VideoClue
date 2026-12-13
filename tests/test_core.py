"""Offline smoke tests for subtitle parsing, grouping and persistence."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from vs_core import subtitles as sub
from vs_core.errors import NotFound, ValidationError
from vs_core.models import Segment, VideoRef
from vs_core.store import Store

SRT = """1
00:00:00,000 --> 00:00:09,120
我看好消费 也看好低估值

2
00:00:09,120 --> 00:00:17,400
盯盘又不赚钱 那你还盯什么

3
00:00:17,400 --> 00:00:30,000
炒股靠手速 你比得过程序吗
"""

VTT = """WEBVTT

00:00.000 --> 00:05.000
Hello <c>world</c>

00:05.000 --> 00:10.000
第二条 &nbsp; 字幕
"""

BILI = json.dumps(
    {"body": [{"from": 0.12, "to": 3.08, "content": "第一条"}, {"from": 3.1, "to": 6.0, "content": "第二条"}]},
    ensure_ascii=False,
)


def video(key: str = "bv1", title: str = "测试视频") -> VideoRef:
    return VideoRef(platform="bilibili", video_id=key, url=f"https://www.bilibili.com/video/{key}", title=title)


class SubtitleTests(unittest.TestCase):
    def test_srt(self):
        segs = sub.parse_srt(SRT)
        self.assertEqual(len(segs), 3)
        self.assertAlmostEqual(segs[0].end, 9.12)
        self.assertIn("低估值", segs[0].text)

    def test_vtt(self):
        segs = sub.parse_vtt(VTT)
        self.assertEqual(len(segs), 2)
        self.assertEqual(segs[0].text, "Hello world")
        self.assertNotIn("&nbsp;", segs[1].text)

    def test_bili_json(self):
        segs = sub.parse_bili_json(BILI)
        self.assertEqual(len(segs), 2)
        self.assertAlmostEqual(segs[0].start, 0.12)

    def test_auto_detect(self):
        self.assertEqual(len(sub.parse_auto(SRT)), 3)
        self.assertEqual(len(sub.parse_auto(VTT)), 2)
        self.assertEqual(len(sub.parse_auto(BILI)), 2)

    def test_invalid_format(self):
        with self.assertRaises(ValidationError):
            sub.parse_auto("just some random text")

    def test_normalize_edge_cases(self):
        segs = sub.normalize([
            Segment(5, 4, "倒序"), Segment(0, 2, "  "), Segment(0, 1, "首句"), Segment(1.1, 2, "首句")
        ])
        self.assertEqual(len(segs), 2)
        self.assertEqual(segs[0].text, "首句")
        self.assertGreaterEqual(segs[1].end, segs[1].start)

    def test_group_five(self):
        segs = [Segment(i * 10, i * 10 + 9, f"第{i+1}条") for i in range(7)]
        groups = sub.group(segs, 5)
        self.assertEqual(len(groups), 2)
        self.assertEqual(len(groups[0].indices), 5)
        self.assertEqual(groups[0].label, "00:00 - 00:49")
        self.assertIn("第5条", groups[0].text)

    def test_group_invalid(self):
        with self.assertRaises(ValidationError):
            sub.group([], 0)

    def test_bake_and_chunk(self):
        segs = [Segment(i * 30, i * 30 + 25, f"内容{i}" * 200) for i in range(10)]
        chunks = sub.chunk(segs, max_chars=1000, overlap=100)
        self.assertGreater(len(chunks), 3)
        for c in chunks:
            self.assertIn("[", c["text"])
            self.assertLessEqual(c["start"], c["end"])
        self.assertIn("[00:00]", sub.bake(segs))

    def test_srt_roundtrip(self):
        segs = sub.parse_srt(SRT)
        self.assertEqual(len(sub.parse_auto(sub.to_srt(segs), "srt")), 3)
        self.assertIn("低估值", sub.to_txt(segs))
        self.assertIn("## 字幕", sub.to_md("标题", segs, "摘要"))


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "test.db")

    def tearDown(self):
        self.tmp.cleanup()

    def test_save_and_search_cjk(self):
        segs = sub.parse_srt(SRT)
        self.assertEqual(self.store.save_transcript(video(), segs, "platform", "zh"), 3)
        self.assertEqual(len(self.store.get_segments(video().key)), 3)
        hits = self.store.search("低估值")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["label"], "00:00")
        self.assertTrue(self.store.has_transcript(video().key))

    def test_english_fts(self):
        self.store.save_transcript(video(), [Segment(0, 5, "Transformer model"), Segment(5, 9, "low valuation")], "asr", "en")
        self.assertEqual(len(self.store.search("Transformer")), 1)

    def test_resave_replaces(self):
        segs = sub.parse_srt(SRT)
        self.store.save_transcript(video(), segs, "platform")
        other = VideoRef("local", "other", "file:///other")
        self.store.save_transcript(other, [Segment(0, 2, "Independent transcript")], "local")
        known = video()
        known.duration = max(seg.end for seg in segs)
        replacement = [Segment(0, 2, "Replacement transcript")]
        with self.assertRaises(ValidationError):
            self.store.save_transcript(known, replacement, "asr")
        self.assertTrue(self.store.search("低估值", video().key))
        self.store.save_transcript(known, replacement, "asr", force=True)
        self.assertEqual(self.store.stats()["segments"], 2)
        self.assertFalse(self.store.search("低估值", video().key))
        self.assertEqual(len(self.store.search("Replacement", video().key)), 1)
        self.assertEqual(len(self.store.search("Independent", other.key)), 1)
        self.assertEqual(self.store.get_video(video().key)["transcript_source"], "asr")

    def test_empty_query_and_missing_video(self):
        self.assertEqual(self.store.search(""), [])
        with self.assertRaises(NotFound):
            self.store.get_video("bilibili:missing")

    def test_collection_incremental(self):
        self.store.register_collection("c1", "bilibili", "传豆录", "https://example.com", 3)
        self.assertEqual(self.store.new_items("c1", ["a", "b", "c"]), ["a", "b", "c"])
        self.assertEqual(self.store.new_items("c1", ["a", "b", "c", "d"]), ["d"])
        self.assertEqual(len(self.store.list_collections()), 1)
        # failed items must be retryable on the next sync
        self.store.forget_items("c1", ["b"])
        self.assertEqual(self.store.new_items("c1", ["a", "b", "d"]), ["b"])

    def test_jobs_and_summaries(self):
        self.store.set_job("j1", "bilibili:x", "TRANSCRIBE", "PROCESSING")
        self.store.set_job("j1", "bilibili:x", "SUMMARIZE", "READY", "done")
        self.assertEqual(self.store.get_job("j1")["status"], "READY")
        self.store.save_summary("bilibili:x", "brief", "摘要内容", "test-model")
        self.assertEqual(self.store.get_summary("bilibili:x", "brief"), "摘要内容")

    def test_stats_contains_fts_flag(self):
        self.assertIn("fts5", self.store.stats())


if __name__ == "__main__":
    unittest.main(verbosity=2)
