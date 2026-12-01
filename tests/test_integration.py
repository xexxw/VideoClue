"""Offline end-to-end tests: import -> panel -> search -> summary -> batch -> QA."""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from vs_core.adapters.bilibili import BilibiliAdapter
from vs_core.adapters.router import resolve
from vs_core.config import load_settings
from vs_core.errors import AuthRequired, LLMError, UnsupportedURL
from vs_core.http import HttpClient
from vs_core.models import VideoRef
from vs_core.pipeline import VideoSeekService
from vs_core import subtitles as sub

LINES = [
    "我看好消费 也看好低估值",
    "盯盘又不赚钱 那你还盯什么",
    "炒股靠手速 你比得过程序吗",
    "期货能做长期逻辑 你做的是短期反弹",
    "你要这样算踏空 天天都踏空",
    "杠杆拉满 可不是保证金全押上",
    "我看好消费 没说让你现在买煤炭",
    "低估值不等于马上就会涨",
    "先活下来 再谈收益率",
    "别把行业beta当成自己的alpha",
    "复利需要时间 不是需要运气",
    "今天先讲到这里",
]


def make_srt() -> str:
    def ts(value: int) -> str:
        return f"00:{value // 60:02d}:{value % 60:02d},000"

    blocks = []
    for i, line in enumerate(LINES):
        start, end = i * 10, i * 10 + 9
        blocks.append(f"{i+1}\n{ts(start)} --> {ts(end)}\n{line}")
    return "\n\n".join(blocks) + "\n"


class FakeLLM:
    enabled = True

    def summarize_segments(self, segments, title, level="balanced"):
        return f"[00:00] {title} 的摘要（{len(segments)} 条字幕）"

    def batch_summary(self, items):
        return f"合集总结：共 {len(items)} 集"

    def ask(self, question, context, title=""):
        return f"[00:00] 关于「{question}」的回答"


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = patch.dict(os.environ, {
            "VS_DATA_DIR": str(Path(self.tmp.name) / "data"),
            "VS_ASR_ENGINE": "off",
            "VS_LLM_MODE": "direct",
            "VS_LLM_BASE_URL": "",
            "VS_LLM_API_KEY": "",
            "VS_LLM_MODEL": "",
            "VS_BILI_SESSDATA": "",
        })
        self.env.start()
        self.svc = VideoSeekService()
        self.srt = Path(self.tmp.name) / "ep01.srt"
        self.srt.write_text(make_srt(), encoding="utf-8")
        self.key = self.svc.import_file(self.srt, "第一集 低估值")["key"]

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_import_and_panel(self):
        result = self.svc.import_file(self.srt, "第一集 低估值")
        self.assertEqual(result["segments"], 12)
        panel = self.svc.subtitles(result["key"], group_size=5)
        self.assertEqual(len(panel["groups"]), 3)  # ceil(12/5)
        self.assertEqual(len(panel["segments"]), 12)
        self.assertEqual(panel["groups"][0]["label"], "00:00 - 00:49")
        self.assertEqual(panel["video"]["title"], "第一集 低估值")

    def test_search_and_export(self):
        hits = self.svc.search("低估值")
        self.assertEqual(len(hits), 2)
        self.assertTrue(all("低估值" in h["text"] for h in hits))
        srt, mime = self.svc.export(self.key, "srt")
        self.assertEqual(len(sub.parse_auto(srt, "srt")), 12)
        self.assertIn("subrip", mime)
        md, _ = self.svc.export(self.key, "md")
        self.assertIn("# 第一集 低估值", md)
        self.assertIn("## 字幕", md)

    def test_capabilities_and_stats(self):
        caps = self.svc.capabilities()
        self.assertFalse(caps["llm_summary"])
        self.assertFalse(caps["bilibili_subtitle_auth"])
        self.assertIn("fts5", caps)
        self.assertGreaterEqual(self.svc.stats()["videos"], 1)

    def test_llm_required_error_is_explicit(self):
        with self.assertRaises(LLMError):
            self.svc.summarize(self.key)

    def test_summary_cached_with_fake_llm(self):
        self.svc.llm = FakeLLM()
        first = self.svc.summarize(self.key)
        self.assertFalse(first["cached"])
        second = self.svc.summarize(self.key)
        self.assertTrue(second["cached"])
        self.assertEqual(first["summary"], second["summary"])

    def test_batch_summary_with_fake_llm(self):
        self.svc.llm = FakeLLM()
        video = {"key": self.key, "title": "第一集"}
        with patch.object(self.svc.store, "list_videos", return_value=[video]):
            result = self.svc.batch_summary("c1")
        self.assertEqual(result["videos"], 1)
        self.assertIn("合集总结", result["summary"])
        self.assertTrue(self.svc.store.get_summary("c1", "batch:balanced"))

    def test_ask_returns_citations(self):
        self.svc.llm = FakeLLM()
        result = self.svc.ask("低估值什么时候涨", self.key)
        self.assertIn("[00:00]", result["answer"])
        self.assertTrue(result["citations"])
        self.assertTrue(result["used_search"])

    def test_router_dispatch(self):
        settings = load_settings()
        client = HttpClient(settings)
        self.assertIsInstance(resolve("https://www.bilibili.com/video/BV1xx411c7mD", settings, client), BilibiliAdapter)
        self.assertEqual(resolve("https://youtu.be/abc", settings, client).name, "youtube")
        self.assertEqual(resolve("https://www.douyin.com/video/123456", settings, client).name, "generic")
        with self.assertRaises(UnsupportedURL):
            resolve("ftp://example.com/video/1", settings, client)

    def test_bilibili_subtitle_requires_login(self):
        settings = load_settings()
        adapter = BilibiliAdapter(settings, HttpClient(settings))
        with self.assertRaises(AuthRequired):
            adapter.fetch_subtitle(VideoRef(
                platform="bilibili", video_id="BV1xx411c7mD",
                url="https://www.bilibili.com/video/BV1xx411c7mD", cid="123",
                extra={"bvid": "BV1xx411c7mD"},
            ))

    def test_wbi_signature_shape(self):
        settings = load_settings()
        client = HttpClient(settings)
        nav = {"code": 0, "data": {"wbi_img": {
            "img_url": "https://i0.hdslb.com/bfs/wbi/" + "a" * 32 + ".png",
            "sub_url": "https://i0.hdslb.com/bfs/wbi/" + "b" * 32 + ".png",
        }}}
        with patch.object(client, "get_json", return_value=nav):
            adapter = BilibiliAdapter(settings, client)
            signed = adapter._signed({"bvid": "BV1xx411c7mD", "cid": "123"})
        self.assertIn("wts", signed)
        self.assertEqual(len(signed["w_rid"]), 32)
        int(signed["w_rid"], 16)

    def test_bilibili_collection_parse(self):
        settings = load_settings()
        client = HttpClient(settings)
        view = {"code": 0, "data": {
            "title": "传豆录", "duration": 120, "cid": 111, "owner": {"mid": 1},
            "pages": [{"cid": 111, "part": "1", "duration": 120}],
            "ugc_season": {"id": 999, "title": "传豆录", "sections": [{"episodes": [
                {"bvid": "BVaaaaaaaaaa", "cid": 1, "title": "第一集", "duration": 144},
                {"bvid": "BVbbbbbbbbbb", "cid": 2, "title": "第二集", "duration": 105},
            ]}]},
        }}
        with patch.object(client, "get_json", return_value=view):
            parsed = BilibiliAdapter(settings, client).parse("https://www.bilibili.com/video/BVaaaaaaaaaa")
        self.assertTrue(parsed.is_collection)
        self.assertEqual(parsed.total, 2)
        self.assertEqual(parsed.videos[1].title, "第二集")
        self.assertEqual(parsed.videos[0].collection_id, "bili-season-999")


if __name__ == "__main__":
    unittest.main(verbosity=2)
