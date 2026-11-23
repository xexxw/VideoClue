"""Cross-platform regressions for the portable launcher and WorkBuddy job flow."""
from __future__ import annotations

from dataclasses import replace
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import setup_asr

from vs_core.asr import CrispQwenASR
from vs_core.config import load_settings
from vs_core.asr_profiles import recommended_profile
from vs_core.asr_native_worker import aligned_cues
from vs_core.errors import ASRError
from vs_core.models import Segment
from vs_core.pipeline import VideoSeekService
from tests.test_regression import ROOT, service_env


class ASRSetupTests(unittest.TestCase):
    def test_onnx_installs_only_runtime_files_and_reuses_them(self):
        with tempfile.TemporaryDirectory() as tmp, io.BytesIO() as bundle:
            root = Path(tmp)
            files = {"conv_frontend.onnx": b"model"} | {
                f"tokenizer/{name}": b"tokenizer" for name in setup_asr.TOKENIZER_FILES
            }
            with tarfile.open(fileobj=bundle, mode="w:bz2") as archive:
                for name, content in (files | {"test_wavs/demo.wav": b"audio",
                                               "../../unexpected": b"unexpected"}).items():
                    entry = tarfile.TarInfo(f"./{setup_asr.ONNX_BUNDLE}/{name}")
                    entry.size = len(content)
                    archive.addfile(entry, io.BytesIO(content))
            bundle.seek(0)
            with patch.object(setup_asr, "MODELS", root), patch.object(
                setup_asr, "ONNX_SIZES", {"conv_frontend.onnx": 5},
            ), patch.object(setup_asr, "urlopen", return_value=bundle) as fetch:
                setup_asr.prepare_onnx()
                setup_asr.prepare_onnx()
                fetch.assert_called_once()
                target = root / "qwen3-asr-0.6b-onnx"
                self.assertEqual({str(path.relative_to(target).as_posix())
                                  for path in target.rglob("*") if path.is_file()}, set(files))
                self.assertEqual(list(root.iterdir()), [target])


class WorkBuddyReleaseTests(unittest.TestCase):
    def test_installer_preserves_other_connectors_and_rejects_broken_json(self):
        with tempfile.TemporaryDirectory(prefix="声迹 ") as tmp:
            root = Path(tmp)
            config = root / "mcp.json"
            skills = root / "skills"
            command = [sys.executable, str(ROOT / "workbuddy_setup.py"),
                       "--config", str(config), "--skills", str(skills)]

            config.write_text("{broken", encoding="utf-8")
            run = subprocess.run(command, capture_output=True, timeout=10)
            self.assertNotEqual(run.returncode, 0)
            self.assertEqual(config.read_text(encoding="utf-8"), "{broken")
            self.assertFalse(skills.exists())

            existing = {"mcpServers": {"other": {"command": "untouched"}}}
            config.write_text(json.dumps(existing), encoding="utf-8")
            for _ in range(2):
                subprocess.run(command, capture_output=True, timeout=10, check=True)
            installed = json.loads(config.read_text(encoding="utf-8"))
            self.assertEqual(installed["mcpServers"]["other"], existing["mcpServers"]["other"])
            self.assertEqual(len(list(root.glob("*.bak"))), 1)
            self.assertTrue((skills / "videoclue" / "SKILL.md").is_file())
            self.assertEqual(installed["mcpServers"]["videoclue"]["env"]["VS_LLM_MODE"], "workbuddy")

    def test_migration_only_replaces_the_legacy_connector_for_this_checkout(self):
        with tempfile.TemporaryDirectory(prefix="cuetrellis ") as tmp:
            root = Path(tmp)
            config = root / "mcp.json"
            skills = root / "skills"
            legacy_skill = skills / "videoseek" / "SKILL.md"
            legacy_skill.parent.mkdir(parents=True)
            old_manifest = "---\nname: videoseek\n---\n# 声迹 · ShengJi\n"
            legacy_skill.write_text(old_manifest, encoding="utf-8")
            launcher = str(ROOT / "workbuddy_launch.py")
            command = [sys.executable, str(ROOT / "workbuddy_setup.py"),
                       "--config", str(config), "--skills", str(skills), "--update"]

            unrelated = {"command": "python", "args": ["unrelated.py"]}
            config.write_text(json.dumps({"mcpServers": {"videoseek": unrelated}}), encoding="utf-8")
            subprocess.run(command, capture_output=True, timeout=10, check=True)
            self.assertEqual(json.loads(config.read_text())["mcpServers"]["videoseek"], unrelated)
            self.assertTrue(legacy_skill.is_file())

            legacy = {"command": "python", "args": [launcher], "env": {"VS_PORT": "8888"}}
            previous = skills / "cuetrellis" / "SKILL.md"
            previous.parent.mkdir()
            previous.write_text("---\nname: cuetrellis\n---\n# CueTrellis · 声迹\n", encoding="utf-8")
            config.write_text(json.dumps({"mcpServers": {
                "videoseek": legacy, "cuetrellis": legacy, "other": unrelated,
            }}), encoding="utf-8")
            subprocess.run(command, capture_output=True, timeout=10, check=True)
            after = json.loads(config.read_text())["mcpServers"]
            self.assertNotIn("videoseek", after)
            self.assertNotIn("cuetrellis", after)
            self.assertFalse(previous.exists())
            self.assertEqual(after["other"], unrelated)
            self.assertEqual(after["videoclue"]["env"]["VS_PORT"], "8888")
            self.assertFalse(legacy_skill.exists())
            archived, = (root / "skill-backups").glob("*/videoseek/SKILL.md")
            self.assertEqual(archived.read_text(encoding="utf-8"), old_manifest)

    def test_upgrade_preserves_access_to_an_existing_transcript_database(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = service_env(tmp)
            directory = Path(env["VS_DATA_DIR"]).resolve()
            directory.mkdir(parents=True, exist_ok=True)
            old_db = directory / "videoseek.db"
            with patch.dict(os.environ, env):
                old_db.touch()
                service = VideoSeekService()
                imported = service.import_file(ROOT / "data" / "sample.srt", "已入库")
                self.assertEqual(service.settings.db_path, old_db)
                self.assertEqual(VideoSeekService().subtitles(imported["key"])["video"]["title"], "已入库")
            self.assertFalse((directory / "videoclue.db").exists())

    def test_same_mcp_process_can_finish_workbuddy_analysis(self):
        with tempfile.TemporaryDirectory(prefix="声迹 ") as tmp:
            env = os.environ | service_env(tmp) | {"VS_LLM_MODE": "workbuddy"}
            fixture = Path(tmp) / "字幕 sample.srt"
            shutil.copyfile(ROOT / "data" / "sample.srt", fixture)
            with subprocess.Popen(
                [sys.executable, str(ROOT / "workbuddy_launch.py")], cwd=tmp, env=env,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf-8",
            ) as proc:
                requests = [
                    (1, "initialize", {"protocolVersion": "2025-06-18"}),
                    (2, "tools/call", {"name": "import_local_file", "arguments": {
                        "path": str(fixture), "title": "字幕验证",
                    }}),
                ]
                counter = 2

                def rpc(number, method, params):
                    proc.stdin.write(json.dumps({
                        "id": number, "jsonrpc": "2.0", "method": method, "params": params,
                    }, ensure_ascii=False) + "\n")
                    proc.stdin.flush()
                    response = json.loads(proc.stdout.readline())
                    self.assertEqual(response["id"], number)
                    return response["result"]

                def call(name, **args):
                    nonlocal counter
                    counter += 1
                    result = rpc(counter, "tools/call", {"name": name, "arguments": args})
                    self.assertFalse(result.get("isError"), result)
                    return json.loads(result["content"][0]["text"])

                try:
                    self.assertEqual(rpc(*requests[0])["serverInfo"]["name"], "videoclue")
                    imported = json.loads(rpc(*requests[1])["content"][0]["text"])
                    key = imported["key"]
                    self.assertEqual(imported["title"], "字幕验证")
                    profiles = call("get_asr_profiles")
                    self.assertIn(profiles["recommended_profile"], profiles["profiles"])
                    self.assertIn("qwen_weights", profiles["research_sources"])
                    page = call("get_subtitles", key=key, limit=1)
                    self.assertEqual(len(page["segments"]), 1)
                    self.assertEqual(page["next_offset"], 1)
                    self.assertNotEqual(page["segments"], call(
                        "get_subtitles", key=key, limit=1, offset=1,
                    )["segments"])

                    job = call("start_analysis", kind="summary", key=key)["job_id"]
                    answer = "[00:01] 低估值"
                    for _ in range(100):
                        pending = call("llm_pending_requests", job_id=job)["requests"]
                        if pending:
                            self.assertEqual(pending[0]["job_id"], job)
                            self.assertEqual(call("llm_reply", id=pending[0]["id"], content=answer)["replied"], 1)
                            break
                        time.sleep(0.02)
                    else:
                        self.fail("WorkBuddy never received an LLM request")
                    for _ in range(100):
                        result = call("get_job", job_id=job)
                        if result["status"] != "PROCESSING":
                            break
                        time.sleep(0.02)
                    self.assertEqual(result["status"], "READY", result)
                    self.assertEqual(result["result"]["summary"], answer)
                finally:
                    proc.stdin.close()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()


class MLXInputTests(unittest.TestCase):
    @unittest.skipUnless(importlib.util.find_spec("numpy"), "optional ASR runtime required")
    def test_long_silence_splits_audio_without_shifting_speech(self):
        import numpy as np
        from vs_core.asr_native_worker import speech_ranges

        second = 16000
        samples = np.zeros(10 * second + 10, dtype="int16")
        samples[2 * second:3 * second] = -32768
        samples[7 * second:8 * second] = 500
        self.assertEqual(speech_ranges(samples, np), [
            (int(1.75 * second), int(3.25 * second)),
            (int(6.75 * second), int(8.25 * second)),
        ])
        self.assertFalse(speech_ranges(np.zeros(2 * second, dtype="int16"), np))


class LocalMediaReleaseTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("ffmpeg"), "local ffmpeg required")
    def test_local_media_cache_unicode_and_scratch_cleanup(self):
        with tempfile.TemporaryDirectory(prefix="声迹 ") as tmp:
            root = Path(tmp)
            wav = root / "会议 录音.wav"
            with wave.open(str(wav), "wb") as handle:
                handle.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
                handle.writeframes(b"\x00\x01" * 8000)

            class Engine:
                name = "test"
                should_fail = False

                def transcribe(self, path, language):
                    with wave.open(str(path), "rb") as handle:
                        if (handle.getframerate(), handle.getnchannels()) != (16000, 1):
                            raise AssertionError("audio was not normalized")
                    if self.should_fail:
                        raise ASRError("test failure")
                    return [Segment(0, 1, "转写测试")]

            engine = Engine()
            with patch.dict(os.environ, service_env(tmp)), patch(
                "vs_core.pipeline.select_engine", return_value=engine,
            ) as choose:
                svc = VideoSeekService()
                result = svc.import_media(wav)
                self.assertEqual(result["engine"], "test")
                self.assertEqual(result["title"], "会议 录音")
                cached = svc.import_media(wav)
                self.assertEqual(cached, {**result, "cached": True})
                self.assertEqual(choose.call_count, 2)
                engine.name = "qwen-mlx"
                self.assertFalse(svc.import_media(wav)["cached"])
                self.assertTrue(svc.import_media(wav)["cached"])
                svc.settings = replace(svc.settings, qwen_mlx_model="another-model")
                self.assertFalse(svc.import_media(wav)["cached"])
                self.assertFalse(svc.import_media(wav, language="zh")["cached"])
                self.assertTrue(svc.import_media(wav, language="zh")["cached"])
                svc.store.save_summary(result["key"], "balanced", "旧转写摘要")
                engine.should_fail = True
                with self.assertRaises(ASRError):
                    svc.import_media(wav, force=True)
                self.assertEqual(svc.store.get_summary(result["key"], "balanced"), "旧转写摘要")
                engine.should_fail = False
                svc.import_media(wav, force=True)
                self.assertIsNone(svc.store.get_summary(result["key"], "balanced"))
                self.assertFalse(list(root.glob("shengji-*")))
                self.assertEqual(svc.subtitles(result["key"])["segments"][0]["text"], "转写测试")


class ASRProfileTests(unittest.TestCase):
    def test_profiles_match_the_three_hardware_families(self):
        self.assertEqual(recommended_profile({
            "platform": "darwin", "architecture": "arm64", "nvidia_gpus": [],
        }), "apple-silicon")
        self.assertEqual(recommended_profile({
            "platform": "win32", "architecture": "AMD64", "nvidia_gpus": [],
        }), "windows-cpu")
        self.assertEqual(recommended_profile({
            "platform": "win32", "architecture": "AMD64",
            "nvidia_gpus": [{"name": "NVIDIA GeForce RTX 4070 SUPER", "vram_mib": 12282}],
        }), "windows-nvidia")

    def test_qwen_alignment_preserves_punctuation_and_original_offset(self):
        tokens = [SimpleNamespace(text=token, start_time=start, end_time=end)
                  for token, start, end in (("推理额度", 0.2, 1.0), ("核对完成", 1.5, 3.5))]
        self.assertEqual(aligned_cues("推理额度。核对完成！", tokens, 60, 3), [
            {"start": 60.2, "end": 61, "text": "推理额度。"},
            {"start": 61.5, "end": 63, "text": "核对完成！"},
        ])
        self.assertEqual(aligned_cues("另一句。", tokens, 60, 3), [
            {"start": 60, "end": 63, "text": "另一句。"},
        ])

    def test_crisp_profile_requests_alignment_and_reads_utf8_srt(self):
        with tempfile.TemporaryDirectory(prefix="声迹 ") as tmp:
            env = service_env(tmp) | {"VS_CRISP_GPU": "cuda", "VS_CRISP_BIN": "crispasr"}
            with patch.dict(os.environ, env):
                engine = CrispQwenASR(load_settings())

            def run(command, **kwargs):
                self.assertIn("--strict-pipeline", command)
                self.assertIn("--require-word-timestamps", command)
                self.assertEqual(command[command.index("--gpu-backend") + 1], "cuda")
                target = Path(command[command.index("-of") + 1]).with_suffix(".srt")
                target.write_text("1\n00:00:00,250 --> 00:00:02,000\n推理额度\n", encoding="utf-8-sig")
                return subprocess.CompletedProcess(command, 0, "", "")

            with patch.object(engine, "probe"), patch("vs_core.asr.shutil.which", return_value="crispasr"), patch(
                "vs_core.asr.subprocess.run", side_effect=run,
            ):
                self.assertEqual(engine.transcribe(Path(tmp) / "中文.wav", "zh"), [
                    Segment(0.25, 2.0, "推理额度"),
                ])
