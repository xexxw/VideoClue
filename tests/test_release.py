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

    def test_crisp_installs_safely_and_reuses_existing_binary(self):
        import hashlib
        import zipfile
        with tempfile.TemporaryDirectory() as tmp, io.BytesIO() as bundle:
            root = Path(tmp)
            with zipfile.ZipFile(bundle, "w") as zf:
                zf.writestr("crispasr-cuda/crispasr.exe", b"exe")
                zf.writestr("crispasr-cuda/cuda.dll", b"dll")
                zf.writestr("../../evil.dll", b"nope")
            raw_bytes = bundle.getvalue()
            good_sha = hashlib.sha256(raw_bytes).hexdigest()

            # Tampered archive must be rejected before extraction
            with patch.object(setup_asr, "BIN", root), patch.object(
                setup_asr, "CRISP_SHA256", "0" * 64,
            ), patch.object(setup_asr, "urlopen", side_effect=lambda *a, **k: io.BytesIO(raw_bytes)):
                with self.assertRaises(ValueError):
                    setup_asr.prepare_crisp()
            self.assertFalse((root / "crispasr").exists())

            with patch.object(setup_asr, "BIN", root), patch.object(
                setup_asr, "CRISP_SHA256", good_sha,
            ), patch.object(setup_asr, "urlopen", side_effect=lambda *a, **k: io.BytesIO(raw_bytes)) as fetch:
                exe1 = setup_asr.prepare_crisp()
                exe2 = setup_asr.prepare_crisp()
                fetch.assert_called_once()
                self.assertEqual(exe1, exe2)
                self.assertTrue(exe1.is_file())
                self.assertTrue((root / "crispasr" / "cuda.dll").is_file())
                self.assertFalse((root / "evil.dll").exists())

    def test_upsert_dotenv_preserves_existing_keys(self):
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / ".env"
            env_file.write_text("VS_FASTER_MODEL=large-v3\n", encoding="utf-8")
            added = setup_asr.upsert_dotenv(
                {"VS_ASR_ENGINE": "faster-whisper", "VS_FASTER_MODEL": "medium"},
                env_path=env_file,
            )
            self.assertEqual(added, ["VS_ASR_ENGINE"])
            text = env_file.read_text(encoding="utf-8")
            self.assertIn("VS_FASTER_MODEL=large-v3", text)
            self.assertIn("VS_ASR_ENGINE=faster-whisper", text)

    def test_cn_mirror_candidates_and_fallback(self):
        with patch.dict(os.environ, {"VS_MIRROR": "cn", "VS_GITHUB_MIRROR": "https://custom.mirror"}, clear=False):
            self.assertEqual(setup_asr.resolve_mirror(None), "cn")
            self.assertEqual(setup_asr.pip_index_args("cn"), ["-i", setup_asr.CN_PIP_INDEX])
            self.assertEqual(setup_asr.hf_env("cn")["HF_ENDPOINT"], setup_asr.CN_HF_ENDPOINT)
            urls = setup_asr.github_candidates("https://github.com/org/repo/releases/download/v1/a.zip", "cn")
            self.assertTrue(urls[0].startswith("https://custom.mirror/https://github.com/"))
            self.assertEqual(urls[-1], "https://github.com/org/repo/releases/download/v1/a.zip")

        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "out.bin"
            calls: list[str] = []

            def flaky_open(url, timeout=120):
                calls.append(url)
                if len(calls) == 1:
                    raise OSError("mirror down")
                return io.BytesIO(b"payload-ok")

            with patch.object(setup_asr, "urlopen", side_effect=flaky_open):
                setup_asr.download_file("https://github.com/a/b.zip", dest, mirror="cn")
            self.assertEqual(dest.read_bytes(), b"payload-ok")
            self.assertEqual(len(calls), 2)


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
                self.assertFalse(list(root.glob("videoclue-*")))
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
            "nvidia_gpus": [{"name": "NVIDIA GeForce RTX 4060", "vram_mib": 8188}],
        }), "windows-nvidia")
        self.assertEqual(recommended_profile({
            "platform": "linux", "architecture": "x86_64",
            "nvidia_gpus": [{"name": "NVIDIA GeForce RTX 3060", "vram_mib": 6144}],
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

    def test_crisp_retries_without_strict_pipeline_on_alignment_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = service_env(tmp) | {"VS_CRISP_GPU": "cuda", "VS_CRISP_BIN": "crispasr"}
            with patch.dict(os.environ, env):
                engine = CrispQwenASR(load_settings())
            seen: list[bool] = []

            def run(command, **kwargs):
                strict = "--strict-pipeline" in command
                seen.append(strict)
                if strict:
                    return subprocess.CompletedProcess(command, 1, "", "error: strict pipeline alignment failed")
                target = Path(command[command.index("-of") + 1]).with_suffix(".srt")
                target.write_text("1\n00:00:01,000 --> 00:00:03,000\n回退成功\n", encoding="utf-8")
                return subprocess.CompletedProcess(command, 0, "", "")

            with patch.object(engine, "probe"), patch("vs_core.asr.shutil.which", return_value="crispasr"), patch(
                "vs_core.asr.subprocess.run", side_effect=run,
            ):
                segs = engine.transcribe(Path(tmp) / "long.wav", "zh")
            self.assertEqual(seen, [True, False])
            self.assertEqual(segs, [Segment(1.0, 3.0, "回退成功")])

    def test_crisp_models_pre_download_uses_cn_mirror_and_resumes(self):
        test_models = (
            ("qwen3-asr-1.7b-q8_0.gguf", "cstr/qwen3-asr-1.7b-GGUF", 7, b"GGUF"),
            (setup_asr.CRISP_ALIGNER_FILE, "cstr/qwen3-forced-aligner-0.6b-GGUF", 11, b"GGUF"),
            ("ggml-silero-v6.2.0.bin", "ggml-org/whisper-vad", 11, b"lmgg"),
        )
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "crispasr"
            cache.mkdir()
            env_file = Path(tmp) / ".env"
            # Pre-seed a partial download for the first model to verify Range resume
            first_file = test_models[0][0]
            (cache / f"{first_file}.part").write_bytes(b"GGU")
            # Pre-seed a 1-byte corrupted placeholder for the second model: must be replaced, not reused
            (cache / test_models[1][0]).write_bytes(b"x")
            requests_seen: list[tuple[str, str | None]] = []

            class FakeResp(io.BytesIO):
                def __init__(self, data: bytes, status: int, headers: dict[str, str] | None = None) -> None:
                    super().__init__(data)
                    self.status = status
                    self.headers = headers or {}

                def __enter__(self):
                    return self

                def __exit__(self, *_):
                    return False

            def fake_open(req, timeout=120):
                url = req.full_url if hasattr(req, "full_url") else str(req)
                rng = req.get_header("Range") if hasattr(req, "get_header") else None
                requests_seen.append((url, rng))
                if rng == "bytes=3-":
                    return FakeResp(b"F123", 206, {"Content-Range": "bytes 3-6/7", "Content-Length": "4"})
                if url.endswith(".bin"):
                    return FakeResp(b"lmgg-vadbin", 200, {"Content-Length": "11"})
                return FakeResp(b"GGUF-align!", 200, {"Content-Length": "11"})

            with patch.dict(os.environ, {}, clear=False), \
                    patch.object(setup_asr, "CRISP_MODELS", test_models), \
                    patch.object(setup_asr, "urlopen", side_effect=fake_open):
                os.environ.pop("HF_ENDPOINT", None)
                setup_asr.prepare_crisp_models(mirror="cn", cache_dir=cache, env_path=env_file)
                # Second call reuses existing valid files without network calls
                setup_asr.prepare_crisp_models(mirror="cn", cache_dir=cache, env_path=env_file)

            self.assertEqual(len(requests_seen), 3)
            self.assertTrue(all(url.startswith("https://hf-mirror.com/") for url, _ in requests_seen))
            self.assertEqual(requests_seen[0][1], "bytes=3-")
            self.assertEqual((cache / first_file).read_bytes(), b"GGUF123")
            self.assertEqual((cache / test_models[1][0]).read_bytes(), b"GGUF-align!")
            for filename, _, size, _ in test_models:
                self.assertEqual((cache / filename).stat().st_size, size)
            env_text = env_file.read_text(encoding="utf-8")
            self.assertIn(f"VS_CRISP_ALIGNER={setup_asr.CRISP_ALIGNER_FILE}", env_text)
            self.assertIn("HF_ENDPOINT=https://hf-mirror.com", env_text)

    def test_download_resumable_rejects_range_mismatch_and_truncated_body(self):
        class FakeResp(io.BytesIO):
            def __init__(self, data: bytes, status: int, headers: dict[str, str] | None = None) -> None:
                super().__init__(data)
                self.status = status
                self.headers = headers or {}

            def __enter__(self):
                return self

            def __exit__(self, *_):
                return False

        with tempfile.TemporaryDirectory() as tmp:
            dest_a = Path(tmp) / "a.gguf"
            (Path(tmp) / "a.gguf.part").write_bytes(b"abc")
            with patch.object(
                setup_asr, "urlopen",
                return_value=FakeResp(b"abcdef", 206, {"Content-Range": "bytes 0-5/6", "Content-Length": "6"}),
            ):
                with self.assertRaises(OSError):
                    setup_asr.download_resumable("https://hf-mirror.com/x/a.gguf", dest_a)
            self.assertFalse(dest_a.exists())
            self.assertFalse((Path(tmp) / "a.gguf.part").exists())

            dest_b = Path(tmp) / "b.gguf"
            with patch.object(
                setup_asr, "urlopen",
                return_value=FakeResp(b"abc", 200, {"Content-Length": "8"}),
            ):
                with self.assertRaises(OSError):
                    setup_asr.download_resumable("https://hf-mirror.com/x/b.gguf", dest_b)
            self.assertFalse(dest_b.exists())

            # Unknown total length '*' in 206 Content-Range must not promote .part to final file
            dest_c = Path(tmp) / "c.gguf"
            (Path(tmp) / "c.gguf.part").write_bytes(b"abc")
            with patch.object(
                setup_asr, "urlopen",
                return_value=FakeResp(b"def", 206, {"Content-Range": "bytes 3-5/*", "Content-Length": "3"}),
            ):
                with self.assertRaises(OSError):
                    setup_asr.download_resumable("https://hf-mirror.com/x/c.gguf", dest_c)
            self.assertFalse(dest_c.exists())

    def test_crisp_does_not_retry_when_aligner_model_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = service_env(tmp) | {"VS_CRISP_GPU": "cuda", "VS_CRISP_BIN": "crispasr"}
            with patch.dict(os.environ, env):
                engine = CrispQwenASR(load_settings())
            calls: list[list[str]] = []

            def run(command, **kwargs):
                calls.append(command)
                return subprocess.CompletedProcess(
                    command, 1, "", "error: aligner model not found: qwen3-forced-aligner-0.6b-q8_0.gguf"
                )

            with patch.object(engine, "probe"), patch("vs_core.asr.shutil.which", return_value="crispasr"), patch(
                "vs_core.asr.subprocess.run", side_effect=run,
            ):
                with self.assertRaises(ASRError):
                    engine.transcribe(Path(tmp) / "sample.wav", "zh")
            self.assertEqual(len(calls), 1)

    def test_setup_asr_python_version_policy_allows_py313_for_windows_nvidia(self):
        self.assertTrue(setup_asr.python_supported("windows-nvidia", (3, 13)))
        self.assertTrue(setup_asr.python_supported("windows-cuda-whisper", (3, 13)))
        self.assertFalse(setup_asr.python_supported("windows-nvidia", (3, 9)))
        self.assertTrue(setup_asr.python_supported("windows-cpu", (3, 12)))
        self.assertFalse(setup_asr.python_supported("windows-cpu", (3, 13)))
        self.assertFalse(setup_asr.python_supported("apple-silicon", (3, 13)))
