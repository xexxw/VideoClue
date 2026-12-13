"""Regression tests for the hardening pass: config, parsing, adapters, CLI, pipeline."""
from __future__ import annotations

import dataclasses
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import wave
from pathlib import Path
from unittest.mock import patch

from vs_core import subtitles as sub
from vs_core.adapters.bilibili import BilibiliAdapter
from vs_core.adapters.media import fetch_subtitle_files
from vs_core.adapters.youtube import YouTubeAdapter
from vs_core.asr import OpenAICompatibleASR, _from_char_timestamps
from vs_core.config import load_dotenv, load_settings, probe_environment
from vs_core.errors import ASRError, AuthRequired, ConfigError, SourceError, ValidationError, VideoSeekError
from vs_core.http import HttpClient
from vs_core.models import Segment, VideoRef
from vs_core.pipeline import VideoSeekService
from vs_core.store import Store

ROOT = Path(__file__).resolve().parent.parent
SAMPLE = ROOT / "data" / "sample.srt"


def service_env(tmp: str) -> dict:
    return {
        "VS_DATA_DIR": str(Path(tmp) / "data"),
        "VS_ASR_ENGINE": "off",
        "VS_LLM_MODE": "direct",
        "VS_LLM_BASE_URL": "",
        "VS_LLM_API_KEY": "",
        "VS_LLM_MODEL": "",
        "VS_BILI_SESSDATA": "",
        "VS_BILI_COOKIES_FILE": "",
    }


class CountingLLM:
    enabled = True

    def __init__(self):
        self.calls = 0

    def summarize_segments(self, segments, title, level="balanced"):
        self.calls += 1
        return f"[00:00] {title} 摘要"

    def batch_summary(self, items):
        return "合集总结"

    def ask(self, question, context, title=""):
        return "[00:00] 回答"


class DotenvTests(unittest.TestCase):
    def test_parses_values_and_preserves_shell_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / ".env"
            env_file.write_text(
                "# comment\n"
                "export VS_TEST_A=hello\n"
                'VS_TEST_B="two words"\n'
                "VS_TEST_C=plain # inline comment\n"
                "VS_TEST_D=\n"
                "NOT_A_VALID_LINE\n",
                encoding="utf-8",
            )
            with patch.dict(os.environ, {"VS_TEST_A": "from-shell"}, clear=False):
                loaded = load_dotenv(env_file)
                self.assertEqual(os.environ["VS_TEST_A"], "from-shell")
                self.assertEqual(os.environ["VS_TEST_B"], "two words")
                self.assertEqual(os.environ["VS_TEST_C"], "plain")
                self.assertEqual(os.environ["VS_TEST_D"], "")
            self.assertEqual(loaded, 3)
            self.assertNotIn("VS_TEST_B", os.environ)

    def test_missing_file_is_silent(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(load_dotenv(Path(tmp) / "absent"), 0)


class ChunkTests(unittest.TestCase):
    def setUp(self):
        self.segs = [Segment(i * 5, i * 5 + 4, f"L{i}abcde" * 2) for i in range(60)]

    def test_chunk_start_matches_its_first_line(self):
        chunks = sub.chunk(self.segs, max_chars=500, overlap=100)
        self.assertGreater(len(chunks), 2)
        for c in chunks:
            first = c["text"].splitlines()[0]
            self.assertTrue(
                first.startswith("[" + sub.format_time(c["start"]) + "]"),
                f"chunk start={c['start']} but first line is {first[:9]}",
            )
            self.assertLessEqual(c["start"], c["end"])

    def test_overlap_carries_lines(self):
        chunks = sub.chunk(self.segs, max_chars=500, overlap=100)
        for prev, cur in zip(chunks, chunks[1:]):
            self.assertTrue(set(prev["text"].splitlines()) & set(cur["text"].splitlines()))

    def test_overlap_survives_long_cues(self):
        long = [Segment(i * 10, i * 10 + 9, f"内容{i}" * 200) for i in range(10)]
        chunks = sub.chunk(long, max_chars=1000, overlap=100)
        self.assertGreater(len(chunks), 2)
        self.assertTrue(set(chunks[0]["text"].splitlines()) & set(chunks[1]["text"].splitlines()))


class AsrTimestampTests(unittest.TestCase):
    def test_punctuation_does_not_shift_timestamps(self):
        text = "你好，世界！" + "测试内容" * 8
        stamps = [[i * 100, (i + 1) * 100] for i in range(len(text))]
        segs = _from_char_timestamps(text, stamps)
        self.assertGreaterEqual(len(segs), 2)
        self.assertEqual(segs[0].start, 0.0)
        self.assertTrue(segs[0].text.startswith("你好，"))
        self.assertAlmostEqual(segs[1].start, 2.0)  # 20 chars per cue at 100ms each


class BilibiliSubtitleTests(unittest.TestCase):
    def test_url_validation(self):
        validate = BilibiliAdapter._validate_subtitle_url
        validate("https://i0.hdslb.com/bfs/subtitle/abc.json", "123")
        validate("https://api.bilibili.com/x/y?cid=123&auth_key=x", "123")
        for bad in ("https://evil.example.com/x.json",
                    "https://i0.hdslb.com/x.json?cid=999",
                    "file:///etc/passwd"):
            with self.assertRaises(SourceError):
                validate(bad, "123")

    def test_ai_subtitle_url_ownership_guard(self):
        belongs = BilibiliAdapter._subtitle_url_belongs_to
        ai = "https://aisubtitle.hdslb.com/bfs/ai_subtitle/prod/11739165674862242500426838abc?auth_key=x"
        self.assertTrue(belongs(ai, "42500426838"))
        self.assertFalse(belongs(ai, "99999999"))
        # Manual captions legitimately omit cid and must not be rejected.
        manual = "https://i0.hdslb.com/bfs/subtitle/abc.json"
        self.assertTrue(belongs(manual, "42500426838"))

    def test_cdn_url_without_cid_is_accepted(self):
        payload = {"code": 0, "data": {"subtitle": {"subtitles": [
            {"lan": "zh-cn", "subtitle_url": "https://i0.hdslb.com/bfs/subtitle/123abc.json"}]}}}
        caption = json.dumps({"body": [
            {"from": 0, "to": 2, "content": "第一句"},
            {"from": 2, "to": 4, "content": "第二句"}]}, ensure_ascii=False)
        with patch.dict(os.environ, {"VS_BILI_SESSDATA": "cookie", "VS_ASR_ENGINE": "off"}):
            settings = load_settings()
            client = HttpClient(settings)
            adapter = BilibiliAdapter(settings, client)
            with patch.object(client, "get_json", return_value=payload), \
                    patch.object(client, "get_text", return_value=caption):
                segs, lang = adapter.fetch_subtitle(VideoRef(
                    platform="bilibili", video_id="BVaaaaaaaaaa",
                    url="https://www.bilibili.com/video/BVaaaaaaaaaa", cid="123",
                    extra={"bvid": "BVaaaaaaaaaa"},
                ))
        self.assertEqual(len(segs), 2)
        self.assertEqual(lang, "zh-cn")

    def test_ytdlp_fallback_when_api_url_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"VS_BILI_SESSDATA": "cookie", "VS_DATA_DIR": tmp,
                                         "VS_ASR_ENGINE": "off"}):
                settings = load_settings()
                client = HttpClient(settings)
                adapter = BilibiliAdapter(settings, client)
                video = VideoRef("bilibili", "BVaaaaaaaaaa",
                                 "https://www.bilibili.com/video/BVaaaaaaaaaa",
                                 cid="123", extra={"bvid": "BVaaaaaaaaaa"})
                # API returns a track but withholds the CDN URL.
                empty_track = {"code": 0, "data": {"subtitle": {
                    "subtitles": [{"lan": "ai-zh", "subtitle_url": ""}]}}}
                fallback_segs = [Segment(0, 2, "兜底字幕"), Segment(2, 4, "第二句")]
                with patch.object(client, "get_json", return_value=empty_track), \
                        patch.object(adapter, "_fetch_subtitle_via_ytdlp",
                                     return_value=(fallback_segs, "ai-zh")) as fallback:
                    segs, lang = adapter.fetch_subtitle(video)
                self.assertEqual(len(segs), 2)
                self.assertEqual(lang, "ai-zh")
                self.assertEqual(fallback.call_count, 1)

    def test_stray_subtitle_url_is_rejected(self):
        """Bilibili sometimes returns a CDN URL for a different video; cid must match."""
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"VS_BILI_SESSDATA": "cookie", "VS_DATA_DIR": tmp,
                                         "VS_ASR_ENGINE": "off"}):
                settings = load_settings()
                client = HttpClient(settings)
                adapter = BilibiliAdapter(settings, client)
                # URL path contains a DIFFERENT cid (999) than requested (123).
                payload = {"code": 0, "data": {"subtitle": {"subtitles": [
                    {"lan": "ai-zh", "subtitle_url":
                     "https://i0.hdslb.com/bfs/ai_subtitle/prod/999wrong.json"}]}}}
                with patch.object(client, "get_json", return_value=payload), \
                        patch.object(adapter, "_fetch_subtitle_via_ytdlp",
                                     side_effect=SourceError("no fallback subtitle")):
                    with self.assertRaises(SourceError):
                        adapter.fetch_subtitle(VideoRef(
                            platform="bilibili", video_id="BVaaaaaaaaaa",
                            url="https://www.bilibili.com/video/BVaaaaaaaaaa",
                            cid="123", extra={"bvid": "BVaaaaaaaaaa"}))

    def test_resolve_cid_strips_part_suffix(self):
        settings = load_settings()
        adapter = BilibiliAdapter(settings, HttpClient(settings))
        video = VideoRef(platform="bilibili", video_id="BVaaaaaaaaaa_p2",
                         url="https://www.bilibili.com/video/BVaaaaaaaaaa?p=2")
        with patch.object(adapter, "_view", return_value={"cid": 77}) as view:
            self.assertEqual(adapter._resolve_cid(video), "77")
        view.assert_called_once_with({"bvid": "BVaaaaaaaaaa"})


class CollectionQuestionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = patch.dict(os.environ, service_env(self.tmp.name))
        self.env.start()
        self.svc = VideoSeekService()
        for n in (1, 2):
            self.svc.store.save_transcript(
                VideoRef("local", f"v{n}", "x", f"视频{n}"),
                [Segment(0, 5, "低估值不等于马上涨"), Segment(5, 10, "复利需要时间")], "local")
        self.llm = CountingLLM()
        self.svc.llm = self.llm

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_sample_covers_all_videos(self):
        rows = self.svc.store.sample_segments(4)
        self.assertEqual({r["video_key"] for r in rows}, {"local:v1", "local:v2"})

    def test_ask_without_key_uses_collection(self):
        result = self.svc.ask("一个搜索不到的问题", None)
        self.assertEqual(result["title"], "合集")
        self.assertTrue(result["citations"])
        self.assertFalse(result["used_search"])

    def test_batch_force_regenerates_each_video(self):
        video = {"key": "local:v1", "title": "第一集"}
        with patch.object(self.svc.store, "list_videos", return_value=[video]):
            self.svc.batch_summary("c1")
            first = self.llm.calls
            self.svc.batch_summary("c1", force=True)
        self.assertGreater(self.llm.calls, first)


class ImportEncodingTests(unittest.TestCase):
    def test_gb18030_srt(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, service_env(tmp)):
                svc = VideoSeekService()
                path = Path(tmp) / "gb.srt"
                path.write_bytes("1\n00:00:00,000 --> 00:00:02,000\n低估值不等于上涨\n".encode("gb18030"))
                result = svc.import_file(path)
                self.assertEqual(result["segments"], 1)
                self.assertIn("低估值", svc.store.get_segments(result["key"])[0].text)


class YouTubeCaptionTests(unittest.TestCase):
    def test_stale_caption_files_are_removed(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, service_env(tmp)):
                settings = load_settings()
                workdir = Path(tmp) / "subs"
                workdir.mkdir()
                stale = workdir / "cap.en.srt"
                stale.write_text("stale", encoding="utf-8")
                fresh = workdir / "cap.zh.srt"

                def fake_ytdlp(settings, args, timeout=180, allow_nonzero=False):
                    fresh.write_text("1\n00:00:00,000 --> 00:00:01,000\n新的\n", encoding="utf-8")
                    return ""

                with patch("vs_core.adapters.media.ytdlp", side_effect=fake_ytdlp):
                    produced = fetch_subtitle_files(settings, "https://example.com", workdir, "all")
                self.assertEqual(len(produced), 1)
                self.assertFalse(stale.exists())
                self.assertEqual(produced[0], fresh)

    def test_chinese_track_is_preferred(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, service_env(tmp)):
                settings = load_settings()
                adapter = YouTubeAdapter(settings, HttpClient(settings))
                en = Path(tmp) / "cap.en.srt"
                zh = Path(tmp) / "cap.zh-Hans.srt"
                en.write_text("1\n00:00:00,000 --> 00:00:01,000\nEnglish\n", encoding="utf-8")
                zh.write_text("1\n00:00:00,000 --> 00:00:01,000\n中文字幕\n", encoding="utf-8")
                video = VideoRef("youtube", "abcdefghijk", "https://www.youtube.com/watch?v=abcdefghijk")
                with patch("vs_core.adapters.youtube.fetch_subtitle_files", return_value=[en, zh]):
                    segs, _ = adapter.fetch_subtitle(video)
                self.assertEqual(segs[0].text, "中文字幕")


class CliRegressionTests(unittest.TestCase):
    def _run(self, *args, env_extra=None):
        env = dict(os.environ)
        env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
        env.update(env_extra or {})
        return subprocess.run([sys.executable, "-m", "vs_core", *args], cwd=ROOT,
                              env=env, capture_output=True, text=True, timeout=30)

    def test_module_entry_uses_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = self._run("doctor", env_extra=service_env(tmp))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("capabilities", result.stdout)

    def test_error_has_exit_code_one(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = self._run("import-file", str(Path(tmp) / "missing.srt"), env_extra=service_env(tmp))
        self.assertEqual(result.returncode, 1)
        self.assertIn("not_found", result.stdout)

    def test_doctor_settings_redacts_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = self._run("doctor", "--settings",
                               env_extra=service_env(tmp) | {"VS_LLM_API_KEY": "supersecret"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("supersecret", result.stdout)
        self.assertIn('"llm_api_key": "***"', result.stdout)

    def test_export_creates_parent_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = service_env(tmp)
            imported = self._run("import-file", str(SAMPLE), env_extra=env)
            self.assertEqual(imported.returncode, 0, imported.stderr)
            key = json.loads(imported.stdout)["key"]
            out = Path(tmp) / "nested" / "dir" / "out.md"
            result = self._run("export", key, "--fmt", "md", "--out", str(out), env_extra=env)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(out.is_file())
            self.assertIn("## 字幕", out.read_text(encoding="utf-8"))


class AsrConfigurationTests(unittest.TestCase):
    def _env(self, tmp, **extra):
        return service_env(tmp) | {
            "VS_LLM_BASE_URL": "https://api.openai.com/v1",
            "VS_LLM_API_KEY": "sk-llm",
            "VS_LLM_MODEL": "gpt-4o-mini",
            "VS_ASR_ENGINE": "openai",
        } | extra

    def _engine(self, tmp, **extra):
        with patch.dict(os.environ, self._env(tmp, **extra)):
            return OpenAICompatibleASR(load_settings())

    def test_asr_endpoint_can_decouple_from_llm(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, self._env(tmp, VS_ASR_BASE_URL="https://api.groq.com/openai/v1",
                                                  VS_ASR_API_KEY="gsk-asr")):
                s = load_settings()
                self.assertEqual(s.llm_base_url, "https://api.openai.com/v1")
                self.assertEqual(s.asr_base_url, "https://api.groq.com/openai/v1")
                self.assertEqual(s.asr_api_key, "gsk-asr")
                self.assertTrue(s.has_cloud_asr)
                self.assertEqual(s.capabilities()["asr_base_url"], s.asr_base_url)

    def test_asr_defaults_to_llm_endpoint(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, self._env(tmp)):
                s = load_settings()
                self.assertEqual(s.asr_base_url, s.llm_base_url)
                self.assertEqual(s.asr_api_key, s.llm_api_key)

    def test_invalid_asr_limits_are_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, self._env(tmp, VS_ASR_MAX_MB="0")):
                with self.assertRaises(ConfigError):
                    load_settings()

    def test_post_uses_asr_credentials_and_clean_json_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            eng = self._engine(tmp, VS_ASR_BASE_URL="https://api.groq.com/openai/v1", VS_ASR_API_KEY="gsk-asr")
            wav = Path(tmp) / "x.wav"
            wav.write_bytes(b"RIFFfake")
            seen = []

            class Resp:
                def __enter__(self): return self
                def __exit__(self, *a): return False
                def read(self): return b'{"text":"hi"}'

            def fake(req, timeout=None):
                seen.append((req.full_url, req.get_header("Authorization"), req.data))
                return Resp()

            with patch("urllib.request.urlopen", side_effect=fake):
                eng._post(wav, "verbose_json", "zh")
                eng._post(wav, "json", "zh")
            self.assertTrue(all(u.startswith("https://api.groq.com/openai/v1/") for u, _, _ in seen))
            self.assertTrue(all(a == "Bearer gsk-asr" for _, a, _ in seen))
            self.assertIn(b"timestamp_granularities", seen[0][2])
            self.assertNotIn(b"timestamp_granularities", seen[1][2])

    def test_network_failure_is_not_reuploaded(self):
        with tempfile.TemporaryDirectory() as tmp:
            eng = self._engine(tmp)
            wav = Path(tmp) / "x.wav"
            wav.write_bytes(b"RIFF")
            calls = {"n": 0}

            def fail(req, timeout=None):
                calls["n"] += 1
                raise urllib.error.URLError("offline")

            with patch("urllib.request.urlopen", side_effect=fail):
                with self.assertRaises(ASRError):
                    eng._transcribe_file(wav, "zh")
            self.assertEqual(calls["n"], 1)

    def test_http_rejection_falls_back_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            eng = self._engine(tmp)
            wav = Path(tmp) / "x.wav"
            wav.write_bytes(b"RIFF")
            bodies = []

            class Resp:
                def __enter__(self): return self
                def __exit__(self, *a): return False
                def read(self): return b'{"text":"hi"}'

            def fake(req, timeout=None):
                bodies.append(req.data)
                if len(bodies) == 1:
                    raise urllib.error.HTTPError(req.full_url, 400, "bad", {}, None)
                return Resp()

            with patch("urllib.request.urlopen", side_effect=fake):
                segs = eng._transcribe_file(wav, "zh")
            self.assertEqual(len(bodies), 2)
            self.assertNotIn(b"timestamp_granularities", bodies[1])
            self.assertEqual(len(segs), 1)

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg not installed")
    def test_oversize_audio_is_split_with_offset_timestamps(self):
        with tempfile.TemporaryDirectory() as tmp:
            wav = Path(tmp) / "long.wav"
            with wave.open(str(wav), "wb") as w:
                w.setnchannels(1); w.setsampwidth(2); w.setframerate(16000)
                w.writeframes(b"\x00\x00" * (16000 * 70))  # 70s => 2.14 MB
            settings = dataclasses.replace(self._engine(tmp).settings, asr_max_mb=2, asr_split_minutes=1)
            eng = OpenAICompatibleASR(settings)
            calls = []

            def fake(part, language):
                calls.append(part.name)
                return [Segment(0.0, 2.0, "片段")]

            with patch.object(eng, "_transcribe_file", side_effect=fake):
                segs = eng.transcribe(wav, "zh")
            self.assertEqual(len(calls), 2)
            self.assertEqual([(round(s.start), round(s.end)) for s in segs], [(0, 2), (60, 62)])
            self.assertFalse(list(Path(tmp).glob("*.part*.wav")))

            with patch.dict(os.environ, {}):
                disabled = OpenAICompatibleASR(dataclasses.replace(settings, asr_split_minutes=0))
            with self.assertRaises(ASRError) as cm:
                disabled.transcribe(wav, "zh")
            self.assertIn("hint", cm.exception.context)


class DiagnosticsTests(unittest.TestCase):
    def test_offline_probe_reports_real_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, service_env(tmp)):
                probe = probe_environment(load_settings(), online=False)
        self.assertIn("yt_dlp", probe["checks"])
        self.assertIn("asr_engine", probe["checks"])
        self.assertTrue(probe["hints"])
        self.assertFalse(probe["online"])

    def test_online_probe_uses_mocked_http_and_never_leaks_keys(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = service_env(tmp) | {
                "VS_LLM_BASE_URL": "https://x.test/v1", "VS_LLM_API_KEY": "sk-secret",
                "VS_LLM_MODEL": "m", "VS_BILI_SESSDATA": "bili-secret", "VS_ASR_ENGINE": "off",
            }

            class Resp:
                def __init__(self, payload): self.payload = payload
                status = 200
                def __enter__(self): return self
                def __exit__(self, *a): return False
                def read(self): return json.dumps(self.payload).encode()

            with patch.dict(os.environ, env):
                s = load_settings()
                with patch("vs_core.config.urllib.request.urlopen",
                           side_effect=[Resp({"data": []}), Resp({"data": {"isLogin": True}})]):
                    probe = probe_environment(s, online=True)
            self.assertTrue(probe["checks"]["llm_endpoint"]["ok"])
            self.assertTrue(probe["checks"]["bili_login"]["ok"])
            self.assertNotIn("sk-secret", json.dumps(probe))
            self.assertNotIn("bili-secret", json.dumps(probe))

    def test_capabilities_probe_real_asr_engine(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, service_env(tmp)):
                caps = VideoSeekService().capabilities()
            self.assertIsNone(caps["asr_engine_available"])
            self.assertTrue(caps["asr_engine_reason"])
        with tempfile.TemporaryDirectory() as tmp:
            env = service_env(tmp) | {"VS_ASR_ENGINE": "openai", "VS_LLM_BASE_URL": "https://x/v1",
                                     "VS_LLM_API_KEY": "k", "VS_LLM_MODEL": "m"}
            with patch.dict(os.environ, env):
                self.assertEqual(VideoSeekService().capabilities()["asr_engine_available"], "openai")

    def test_cli_doctor_check_redacts_all_secrets(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = service_env(tmp) | {"VS_LLM_API_KEY": "sk-secret", "VS_ASR_API_KEY": "asr-secret",
                                      "VS_BILI_SESSDATA": "bili-secret"}
            full = dict(os.environ)
            full["PYTHONPATH"] = str(ROOT) + os.pathsep + full.get("PYTHONPATH", "")
            full.update(env)
            r = subprocess.run([sys.executable, "-m", "vs_core", "doctor", "--check", "--settings"],
                               cwd=ROOT, env=full, capture_output=True, text=True, timeout=40)
        self.assertEqual(r.returncode, 0, r.stderr)
        for secret in ("sk-secret", "asr-secret", "bili-secret"):
            self.assertNotIn(secret, r.stdout)
        self.assertIn('"checks"', r.stdout)
        self.assertIn('"***"', r.stdout)


class BilibiliAuthReasonTests(unittest.TestCase):
    @staticmethod
    def _video():
        return VideoRef("bilibili", "BV1", "https://www.bilibili.com/video/BV1",
                        cid="1", extra={"bvid": "BV1"})

    def test_missing_reason(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            os.environ, {"VS_DATA_DIR": tmp, "VS_BILI_SESSDATA": "", "VS_BILI_COOKIES_FILE": ""},
        ):
            s = load_settings()
            adapter = BilibiliAdapter(s, HttpClient(s))
            with self.assertRaises(AuthRequired) as cm:
                adapter.fetch_subtitle(self._video())
        self.assertEqual(cm.exception.context.get("reason"), "missing")

    def test_invalid_reason(self):
        with patch.dict(os.environ, {"VS_BILI_SESSDATA": "stale"}):
            s = load_settings()
            adapter = BilibiliAdapter(s, HttpClient(s))
            with patch.object(adapter.client, "get_json",
                              return_value={"code": -101, "message": "账号未登录"}):
                with self.assertRaises(AuthRequired) as cm:
                    adapter.fetch_subtitle(self._video())
        self.assertEqual(cm.exception.context.get("reason"), "invalid")


class FtsRobustnessTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "t.db"
        Store(self.db).save_transcript(
            VideoRef("local", "v", "x"),
            [Segment(0, 5, "低估值 AND 复利"), Segment(5, 9, '报价 a"b 结束'),
             Segment(9, 12, "OR 测试")], "local")

    def tearDown(self):
        self.tmp.cleanup()

    def test_operator_and_quote_queries_match(self):
        self.assertTrue(Store(self.db).search("AND OR"))
        self.assertTrue(Store(self.db).search('a"b'))

    def test_index_drift_self_heals(self):
        conn = sqlite3.connect(self.db)
        conn.execute("DELETE FROM segments_fts")
        conn.commit()
        conn.close()
        reopened = Store(self.db)
        self.assertTrue(reopened.search("AND"))
        self.assertEqual(reopened.reindex_fts(), 3)

    def test_invalid_json_is_typed_error(self):
        with self.assertRaises(ValidationError):
            sub.parse_auto("{not json")
        with self.assertRaises(ValidationError):
            sub.parse_auto("x", "bogus")
        bad = Path(self.tmp.name) / "broken.json"
        bad.write_text("{not json", encoding="utf-8")
        with patch.dict(os.environ, service_env(self.tmp.name)):
            with self.assertRaises(ValidationError):
                VideoSeekService().import_file(bad)


class McpProtocolTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        env = dict(os.environ)
        env.update(service_env(cls.tmp.name))
        env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
        cls.proc = subprocess.Popen([sys.executable, "-m", "vs_core", "mcp"], cwd=ROOT, env=env,
                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, text=True, bufsize=1)
        cls.counter = 0

    @classmethod
    def tearDownClass(cls):
        cls.proc.stdin.close()
        cls.proc.terminate()
        try:
            cls.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            cls.proc.kill()
        cls.proc.stdout.close()
        cls.proc.stderr.close()
        cls.tmp.cleanup()

    def rpc(self, method, params=None):
        cls = type(self)
        cls.counter += 1
        obj = {"jsonrpc": "2.0", "id": cls.counter, "method": method}
        if params is not None:
            obj["params"] = params
        self.proc.stdin.write(json.dumps(obj) + "\n")
        self.proc.stdin.flush()
        return json.loads(self.proc.stdout.readline())

    def test_version_negotiation(self):
        for asked, expected in (("2025-06-18", "2025-06-18"), ("2024-11-05", "2024-11-05"),
                                ("2099-01-01", "2025-06-18")):
            r = self.rpc("initialize", {"protocolVersion": asked})
            self.assertEqual(r["result"]["protocolVersion"], expected)
        self.assertEqual(self.rpc("initialize", {})["error"]["code"], -32602)

    def test_discovery_and_input_validation(self):
        self.assertEqual(self.rpc("resources/list")["result"], {"resources": []})
        self.assertEqual(self.rpc("prompts/list")["result"], {"prompts": []})
        tools = self.rpc("tools/list")["result"]["tools"]
        self.assertGreaterEqual(len(tools), 12)
        tool_names = {t["name"] for t in tools}
        self.assertTrue({"llm_pending_requests", "llm_reply"} <= tool_names)
        self.assertEqual(self.rpc("tools/call", {"name": "get_status", "arguments": ["bad"]})["error"]["code"], -32602)
        self.assertEqual(self.rpc("nope")["error"]["code"], -32601)


class AsyncIngestionTests(unittest.TestCase):
    @staticmethod
    def _parsed_adapter():
        from vs_core.models import VideoRef
        class Parsed:
            videos = [VideoRef("local", "v1", "x", "标题")]
            collection_id = None
            collection_title = ""
            total = 1
        class Adapter:
            name = "fake"
            def parse(self, url): return Parsed()
            def fetch_subtitle(self, video): return [Segment(0, 5, "异步字幕")], "zh"
            def fetch_audio(self, video, dest): return dest
        return Adapter()

    def _wait(self, svc, job_id):
        for _ in range(200):
            result = svc.get_job_result(job_id)
            if result and result["status"] != "PROCESSING":
                return result
            time.sleep(0.01)
        self.fail(f"async job {job_id} never finished")

    def test_async_success_and_terminal_state_is_persisted(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, service_env(tmp)):
                svc = VideoSeekService()
                events = []
                svc.on_progress(lambda e: events.append(e))
                with patch("vs_core.pipeline.resolve", return_value=self._parsed_adapter()):
                    job_id = svc.process_url_async("https://fake.example/v/1")
                result = self._wait(svc, job_id)
                self.assertEqual(result["status"], "READY")
                self.assertEqual(result["result"]["processed"][0]["segments"], 1)
                # Poller-visible terminal state must also be in SQLite (no race).
                self.assertEqual(svc.store.get_job(job_id)["status"], "READY")
                self.assertTrue(any(e["job_id"] == job_id and e["stage"] == "DONE"
                                    and e["status"] == "READY" for e in events))

    def test_async_failure_is_typed(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, service_env(tmp)):
                svc = VideoSeekService()
                job_id = svc.process_url_async("ftp://example.com/nope")
                result = self._wait(svc, job_id)
                self.assertEqual(result["status"], "FAILED")
                self.assertEqual(result["error"]["code"], "unsupported_url")
                self.assertEqual(svc.store.get_job(job_id)["status"], "FAILED")

    def test_unknown_job_returns_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, service_env(tmp)):
                self.assertIsNone(VideoSeekService().get_job_result("missing"))

    def test_http_async_submit_and_poll(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ)
            env.update(service_env(tmp))
            env["VS_PORT"] = "8931"
            env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
            server = subprocess.Popen([sys.executable, "-m", "vs_core", "serve"], cwd=ROOT, env=env,
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, text=True)
            base = "http://127.0.0.1:8931"
            def call(method, path, body=None):
                data = json.dumps(body).encode() if body is not None else None
                req = urllib.request.Request(base + path, data=data, method=method,
                    headers={"Content-Type": "application/json", "Connection": "close"})
                try:
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        return resp.status, json.loads(resp.read())
                except urllib.error.HTTPError as exc:
                    return exc.code, json.loads(exc.read())
            try:
                for _ in range(60):
                    try:
                        if call("GET", "/health")[0] == 200: break
                    except Exception:
                        time.sleep(0.2)
                status, submitted = call("POST", "/api/process/async", {"url": "ftp://example.com/nope"})
                self.assertEqual(status, 202)
                self.assertTrue(submitted["job_id"])
                for _ in range(100):
                    status, polled = call("GET", "/api/job?id=" + submitted["job_id"])
                    if polled.get("done"): break
                    time.sleep(0.05)
                self.assertEqual(status, 200)
                self.assertTrue(polled["done"])
                self.assertEqual(polled["status"], "FAILED")
                self.assertEqual(polled["error"]["code"], "unsupported_url")
                self.assertEqual(polled["job"]["status"], "FAILED")
                self.assertEqual(call("GET", "/api/job?id=missing")[0], 404)
                self.assertEqual(call("GET", "/api/job")[0], 400)
                self.assertEqual(call("POST", "/api/process", {"url": "ftp://example.com/nope"})[0], 400)
            finally:
                server.terminate()
                try: server.wait(timeout=10)
                except subprocess.TimeoutExpired: server.kill()


class ProductionReadinessTests(unittest.TestCase):
    def test_timeout_config_bounds(self):
        for key, bad in (("VS_LLM_TIMEOUT", "0"), ("VS_LLM_BRIDGE_TIMEOUT", "99999"),
                         ("VS_HTTP_TIMEOUT", "-1")):
            with tempfile.TemporaryDirectory() as tmp:
                with patch.dict(os.environ, service_env(tmp) | {key: bad}):
                    with self.assertRaises(ConfigError):
                        load_settings()

    def test_error_codes_are_stable(self):
        from vs_core.errors import (
            ASRError, AuthRequired, ConfigError, LLMError, NotFound,
            RateLimited, SourceError, SubtitleNotFound, UnsupportedURL,
            ValidationError, VideoSeekError,
        )
        expected = {
            VideoSeekError: "internal_error", ConfigError: "config_error",
            ValidationError: "validation_error", NotFound: "not_found",
            SourceError: "source_error", UnsupportedURL: "unsupported_url",
            AuthRequired: "auth_required", SubtitleNotFound: "subtitle_not_found",
            RateLimited: "rate_limited", ASRError: "asr_error", LLMError: "llm_error",
        }
        for cls, code in expected.items():
            self.assertEqual(cls("x").as_dict()["code"], code)
            self.assertEqual(cls("x").status >= 400, True)

    def test_error_context_is_serializable(self):
        err = VideoSeekError("boom", key="k", count=3)
        data = json.loads(json.dumps(err.as_dict()))
        self.assertEqual(data, {"code": "internal_error", "message": "boom",
                                "key": "k", "count": 3})

    def test_no_hardcoded_user_paths(self):
        import vs_core
        root = Path(vs_core.__file__).parent
        for path in root.rglob("*.py"):
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("97854", text, f"hardcoded user path in {path}")
            self.assertNotIn("anaconda3", text, f"hardcoded conda path in {path}")

    def test_structured_log_respects_level(self):
        from vs_core.server import _log
        with self.assertLogs("videoclue", level="WARNING") as captured:
            _log("warning", "test message", request_id="abc")
        self.assertIn("test message", captured.output[0])
        self.assertIn('"level": "warning"', captured.output[0])


if __name__ == "__main__":
    unittest.main(verbosity=2)
