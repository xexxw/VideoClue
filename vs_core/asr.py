"""Local Qwen ASR profiles, legacy engines and opt-in cloud transcription."""
from __future__ import annotations

import importlib.util
import json
import math
import os
import platform
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
import uuid
import wave
from functools import lru_cache
from pathlib import Path
from typing import Any

from .asr_profiles import PROFILES, hardware, recommended_profile
from .config import Settings
from .errors import ASRError
from .models import Segment
from .subtitles import normalize, parse_srt

_FUNASR_MODEL = "iic/speech_paraformer-large-vad-punc_asr_nat-zh-cn-16k-common-vocab8404-pytorch"
_PUNCT_CHARS = " \t\r\n，。！？、,.!?；;：:-—…《》\"'（）()"


def _has(module: str) -> bool:
    return importlib.util.find_spec(module) is not None


def _from_char_timestamps(text: str, timestamps: list) -> list[Segment]:
    """Paraformer emits per-character timestamps; merge ~20 chars into a cue.

    Index into `text` as-is: dropping punctuation before slicing shifts every
    later cue against its timestamp.
    """
    chars = list(text.strip())
    if not chars:
        return []
    if not timestamps:
        return normalize([Segment(0, 0.5, text.strip())])
    count = min(len(chars), len(timestamps))
    out: list[Segment] = []
    for start_idx in range(0, count, 20):
        end_idx = min(start_idx + 20, count)
        try:
            start = float(timestamps[start_idx][0]) / 1000
            end = float(timestamps[end_idx - 1][1]) / 1000
        except (TypeError, ValueError, IndexError):
            start = end = 0.0
        cue = "".join(chars[start_idx:end_idx]).strip(_PUNCT_CHARS)
        if cue:
            out.append(Segment(start, end, cue))
    return normalize(out)


class ASREngine:
    name = "base"

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def available(self) -> bool:
        return True

    def probe(self) -> None:
        pass

    def transcribe(self, wav: Path, language: str = "zh") -> list[Segment]:
        raise NotImplementedError


class OpenAICompatibleASR(ASREngine):
    """Zero-dependency high-accuracy fallback via /audio/transcriptions."""
    name = "openai"

    def available(self) -> bool:
        return self.settings.has_cloud_asr

    def _post(self, wav: Path, response_format: str, language: str) -> dict:
        boundary = "----VS" + uuid.uuid4().hex
        fields = {
            "model": self.settings.asr_model,
            "response_format": response_format,
        }
        if language and language != "auto":
            fields["language"] = language
        # timestamp_granularities[] is only legal with verbose_json; sending it
        # with response_format=json makes several endpoints reject the fallback.
        if response_format == "verbose_json":
            fields["timestamp_granularities[]"] = "segment"
        parts: list[bytes] = []
        for key, value in fields.items():
            parts.append(
                f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'.encode()
            )
        data = Path(wav).read_bytes()
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="file"; '
            f'filename="{Path(wav).name}"\r\nContent-Type: audio/wav\r\n\r\n'.encode()
            + data + b"\r\n"
        )
        parts.append(f"--{boundary}--\r\n".encode())
        req = urllib.request.Request(
            f"{self.settings.asr_base_url}/audio/transcriptions",
            data=b"".join(parts),
            headers={
                "Authorization": f"Bearer {self.settings.asr_api_key}",
                "Content-Type": f"multipart/form-data; boundary={boundary}",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=max(self.settings.llm_timeout, 300)) as resp:
                return json.loads(resp.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as exc:
            # Only an endpoint rejection warrants a format fallback; a network
            # failure or bad payload must not silently repeat the upload.
            raise ASRError("cloud ASR request rejected", status=exc.code, fallback=True) from exc
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
            raise ASRError("cloud ASR request failed", detail=str(exc)[:200], fallback=False) from exc

    def _transcribe_file(self, wav: Path, language: str) -> list[Segment]:
        try:
            payload = self._post(wav, "verbose_json", language)
        except ASRError as exc:
            if not exc.context.get("fallback"):
                raise
            payload = self._post(wav, "json", language)  # endpoints without verbose_json
        raw_segments: list[dict[str, Any]] = payload.get("segments") or []
        if raw_segments:
            return normalize([
                Segment(float(s.get("start", 0)), float(s.get("end", 0)), str(s.get("text", "")))
                for s in raw_segments
            ])
        text = str(payload.get("text", "")).strip()
        return normalize([Segment(0, 0.5, text)]) if text else []

    def _transcribe_split(self, wav: Path, language: str, chunk_seconds: int) -> list[Segment]:
        """Split an oversized WAV with ffmpeg, then offset each chunk's timestamps."""
        ffmpeg = shutil.which(self.settings.ffmpeg_bin)
        if not ffmpeg:
            raise ASRError("ffmpeg not found; cannot split long audio", binary=self.settings.ffmpeg_bin)
        try:
            with wave.open(str(wav), "rb") as src:
                duration = src.getnframes() / float(src.getframerate() or 16000)
        except (OSError, wave.Error, ZeroDivisionError) as exc:
            raise ASRError("cannot read WAV duration for splitting", detail=str(exc)[:120]) from exc
        limit = self.settings.asr_max_mb * 1024 * 1024
        collected: list[Segment] = []
        offset = 0.0
        for index in range(max(1, math.ceil(duration / chunk_seconds))):
            part = wav.with_name(f"{wav.stem}.part{index:03d}.wav")
            try:
                proc = subprocess.run(
                    [ffmpeg, "-y", "-loglevel", "error", "-ss", str(offset), "-t", str(chunk_seconds),
                     "-i", str(wav), "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", str(part)],
                    capture_output=True, text=True, timeout=300, check=False,
                )
                if proc.returncode != 0 or not part.exists() or part.stat().st_size == 0:
                    raise ASRError("ffmpeg audio split failed", detail=(proc.stderr or "")[-200:], part=index)
                if part.stat().st_size > limit:
                    raise ASRError("split chunk still exceeds the ASR upload limit",
                                   part=index, hint="lower VS_ASR_SPLIT_MINUTES")
                for seg in self._transcribe_file(part, language):
                    collected.append(Segment(seg.start + offset, seg.end + offset, seg.text, seg.speaker))
            finally:
                try:
                    part.unlink(missing_ok=True)
                except OSError:
                    pass
            offset += chunk_seconds
        if not collected:
            raise ASRError("no transcript produced from split audio", path=str(wav))
        return normalize(collected)

    def transcribe(self, wav: Path, language: str = "zh") -> list[Segment]:
        wav = Path(wav)
        try:
            size = wav.stat().st_size
        except OSError as exc:
            raise ASRError("audio file not readable", path=str(wav)) from exc
        if size <= self.settings.asr_max_mb * 1024 * 1024:
            return self._transcribe_file(wav, language)
        if self.settings.asr_split_minutes <= 0:
            raise ASRError(
                "audio exceeds the ASR upload limit",
                size_mb=round(size / 1024 / 1024, 1), limit_mb=self.settings.asr_max_mb,
                hint="enable VS_ASR_SPLIT_MINUTES>0 to split, or raise VS_ASR_MAX_MB",
            )
        return self._transcribe_split(wav, language, self.settings.asr_split_minutes * 60)


@lru_cache(maxsize=8)
def _probe_legacy(python: str) -> bool:
    try:
        proc = subprocess.run([python, "-c", "import torch; import whisper"],
                              capture_output=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


class LocalWhisperASR(ASREngine):
    """Local GPU Whisper via a subprocess running a dependency-equipped Python.

    The main videoseek interpreter stays third-party-free; the worker
    interpreter (VS_ASR_PYTHON) is expected to have torch + openai-whisper.
    """
    name = "whisper-local"

    def __init__(self, settings: Settings) -> None:
        super().__init__(settings)
        self._worker = Path(__file__).with_name("asr_whisper_worker.py")

    def available(self) -> bool:
        return bool(
            self.settings.asr_python
            and Path(self.settings.asr_python).is_file()
            and self._worker.is_file()
            and self.probe_result()
        )

    def probe_result(self) -> bool:
        return _probe_legacy(self.settings.asr_python)

    def transcribe(self, wav: Path, language: str = "zh") -> list[Segment]:
        if not self.available():
            raise ASRError(
                "local Whisper not configured; set VS_ASR_PYTHON to an interpreter "
                "with torch + openai-whisper installed"
            )
        cmd = [
            self.settings.asr_python, str(self._worker), str(wav),
            "--model", self.settings.asr_whisper_model,
            "--device", self.settings.asr_device,
            "--language", language or "auto",
        ]
        env = dict(os.environ)
        env.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")
        try:
            proc = subprocess.run(
                cmd, capture_output=True, text=True, timeout=self.settings.asr_timeout, check=False, encoding="utf-8", errors="replace",
                env=env,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ASRError("local Whisper worker failed to run",
                           detail=str(exc)[:200]) from exc
        try:
            payload = json.loads(proc.stdout.strip().splitlines()[-1])
        except (IndexError, json.JSONDecodeError) as exc:
            raise ASRError(
                "local Whisper worker returned no JSON",
                detail=(proc.stderr or "")[-250:],
            ) from exc
        if payload.get("error"):
            raise ASRError("local Whisper inference failed",
                           detail=str(payload["error"])[:250])
        raw = payload.get("segments") or []
        segments = [
            Segment(float(s["start"]), float(s["end"]), str(s["text"]))
            for s in raw if str(s.get("text", "")).strip()
        ]
        return normalize(segments)


def _run_native(command: tuple[str, ...], timeout: int) -> dict:
    try:
        proc = subprocess.run(
            command, capture_output=True, encoding="utf-8", errors="replace", timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise ASRError("native ASR timed out", seconds=timeout) from exc
    except OSError as exc:
        raise ASRError("could not start native ASR", detail=str(exc)[:250]) from exc
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise ASRError("invalid native ASR response", detail=proc.stderr.strip()[-350:]) from exc
    if not isinstance(payload, dict) or proc.returncode:
        detail = payload.get("error") if isinstance(payload, dict) else None
        raise ASRError("native ASR failed", detail=str(detail or proc.stderr)[-350:])
    return payload


@lru_cache(maxsize=16)
def _probe_native(command: tuple[str, ...]) -> str:
    try:
        _run_native(command + ("--probe",), 25)
    except ASRError as exc:
        return str(exc.context.get("detail") or exc)[:350]
    return ""


class NativeProcessASR(ASREngine):
    @property
    def command(self) -> tuple[str, ...]:
        raise NotImplementedError

    def probe(self) -> None:
        detail = _probe_native(self.command)
        if detail:
            raise ASRError(f"{self.name} runtime unavailable", detail=detail)

    def available(self) -> bool:
        return not _probe_native(self.command)

    def transcribe(self, wav: Path, language: str = "auto") -> list[Segment]:
        result = _run_native(self.command + ("--wav", str(wav), "--language", language or "auto"),
                             self.settings.asr_timeout)
        return normalize([Segment(float(s["start"]), float(s["end"]), str(s["text"]))
                          for s in result["segments"]])


class NativeWhisperASR(NativeProcessASR):
    @property
    def command(self) -> tuple[str, ...]:
        worker = Path(__file__).with_name("asr_native_worker.py")
        mlx = self.name == "mlx-whisper"
        device = "cpu" if mlx else self.settings.asr_faster_device
        model = self.settings.asr_mlx_model if mlx else self.settings.asr_faster_model
        return (self.settings.asr_python or sys.executable, str(worker), self.name,
                "--device", device, "--threads", str(self.settings.asr_threads), "--model", model)


class NativeQwenASR(NativeProcessASR):
    @property
    def command(self) -> tuple[str, ...]:
        worker = Path(__file__).with_name("asr_native_worker.py")
        command = (self.settings.qwen_python or sys.executable, str(worker), self.name,
                   "--threads", str(self.settings.asr_threads))
        if self.name == "qwen-mlx":
            return command + ("--model", self.settings.qwen_mlx_model,
                              "--aligner", self.settings.qwen_mlx_aligner)
        return command + ("--model", self.settings.qwen_onnx_dir)


class MLXQwenASR(NativeQwenASR):
    name = "qwen-mlx"

    def available(self) -> bool:
        return sys.platform == "darwin" and platform.machine().lower() == "arm64" and super().available()

    def probe(self) -> None:
        if sys.platform != "darwin" or platform.machine().lower() != "arm64":
            raise ASRError("qwen-mlx requires arm64 Python on Apple Silicon")
        super().probe()


class OnnxQwenASR(NativeQwenASR):
    name = "qwen-onnx"


@lru_cache(maxsize=8)
def _crisp_version(path: str) -> str:
    try:
        proc = subprocess.run([path, "--version"], capture_output=True, encoding="utf-8",
                              errors="replace", timeout=8)
        if proc.returncode == 0:
            return (proc.stdout + proc.stderr).strip().lower()
    except (OSError, subprocess.SubprocessError):
        pass
    return ""


class CrispQwenASR(ASREngine):
    name = "qwen-crisp"

    def probe(self) -> None:
        exe = shutil.which(self.settings.crisp_bin)
        if not exe:
            raise ASRError("CrispASR binary not found; set VS_CRISP_BIN or put it in bin/")
        version = _crisp_version(exe)
        if not version:
            raise ASRError("CrispASR could not start; verify the release package and driver")
        gpu = self.settings.crisp_gpu
        backends = next((line for line in version.splitlines() if "backends" in line), "")
        supported = {name.strip() for name in backends.partition(":")[2].replace("]", "").split(",")}
        if gpu != "cpu" and gpu not in supported:
            raise ASRError(f"CrispASR binary lacks the {gpu} backend", detail=version[:200])
        if gpu == "cuda" and sys.platform == "win32" and not hardware()["nvidia_gpus"]:
            raise ASRError("NVIDIA GPU is not visible to nvidia-smi")

    def available(self) -> bool:
        try:
            self.probe()
        except ASRError:
            return False
        return True

    def transcribe(self, wav: Path, language: str = "auto") -> list[Segment]:
        self.probe()
        settings = self.settings
        output = wav.with_name("crisp-transcript")
        cmd = [
            shutil.which(settings.crisp_bin) or settings.crisp_bin, "--backend", "qwen3",
            "--gpu-backend", settings.crisp_gpu, "-m", settings.crisp_model,
            "--model-quant", settings.crisp_quant, "--auto-download",
            "--cache-dir", settings.crisp_cache, "-am", settings.crisp_aligner,
            "--vad", "--chunk-seconds", "30", "--vad-max-speech-duration-s", "30",
            "--strict-pipeline", "--require-word-timestamps", "--split-on-punct",
            "-f", str(wav), "-l", language or "auto", "-t", str(settings.asr_threads),
            "-osrt", "-of", str(output),
        ]
        try:
            proc = subprocess.run(cmd, capture_output=True, encoding="utf-8",
                                  errors="replace", timeout=settings.asr_timeout)
        except subprocess.TimeoutExpired as exc:
            raise ASRError("CrispASR timed out", seconds=settings.asr_timeout) from exc
        except OSError as exc:
            raise ASRError("CrispASR could not start", detail=str(exc)[:250]) from exc
        srt = output.with_suffix(".srt")
        if proc.returncode:
            lines = (proc.stderr or proc.stdout).strip().splitlines()
            errors = [line for line in lines if any(word in line.lower()
                      for word in ("error", "failed", "unknown", "required"))]
            raise ASRError("CrispASR transcription or alignment failed", exit_code=proc.returncode,
                           detail=" | ".join((errors or lines)[-4:])[-600:])
        return parse_srt(srt.read_text(encoding="utf-8-sig")) if srt.is_file() else []


class MLXWhisperASR(NativeWhisperASR):
    name = "mlx-whisper"

    def available(self) -> bool:
        return sys.platform == "darwin" and platform.machine() == "arm64" and super().available()

    def probe(self) -> None:
        if sys.platform != "darwin" or platform.machine() != "arm64":
            raise ASRError("mlx-whisper requires native arm64 Python on Apple Silicon")
        super().probe()


class FasterWhisperASR(NativeWhisperASR):
    name = "faster-whisper"


class FunASRASR(ASREngine):
    """Local CUDA Chinese engine (Paraformer + VAD + punctuation, character timestamps)."""
    name = "funasr"

    def __init__(self, settings: Settings) -> None:
        super().__init__(settings)
        self._model = None

    def available(self) -> bool:
        return _has("funasr")

    def transcribe(self, wav: Path, language: str = "zh") -> list[Segment]:
        if not self.available():
            raise ASRError("funasr is not installed")
        if self._model is None:
            from funasr import AutoModel
            try:
                self._model = AutoModel(
                    model=_FUNASR_MODEL, vad_model="fsmn-vad", punc_model="ct-punc", device="cuda:0"
                )
            except Exception:
                self._model = AutoModel(
                    model=_FUNASR_MODEL, vad_model="fsmn-vad", punc_model="ct-punc", device="cpu"
                )
        result = self._model.generate(input=str(wav))
        if not result:
            return []
        item = result[0]
        return _from_char_timestamps(str(item.get("text", "")), item.get("timestamp") or [])


def select_engine(settings: Settings, language: str = "auto") -> ASREngine:
    engines: dict[str, type[ASREngine]] = {
        cls.name: cls for cls in (
            MLXQwenASR, OnnxQwenASR, CrispQwenASR,
            MLXWhisperASR, FasterWhisperASR, FunASRASR, LocalWhisperASR, OpenAICompatibleASR
        )
    }
    if settings.asr_engine == "off":
        raise ASRError("ASR is disabled (VS_ASR_ENGINE=off)")
    if settings.asr_engine != "auto":
        engine = engines[settings.asr_engine](settings)
        if not engine.available():
            engine.probe()
            raise ASRError(f"{engine.name} is unavailable; run doctor --check")
        return engine

    profile = settings.asr_profile if settings.asr_profile != "auto" else recommended_profile()
    preferred = engines[PROFILES[profile]["engine"]](settings)
    if preferred.available():
        return preferred
    if settings.asr_profile == "auto" and profile == "windows-nvidia":
        fallback = OnnxQwenASR(settings)
        if fallback.available():
            return fallback
    cloud = OpenAICompatibleASR(settings)
    if settings.asr_allow_cloud_auto and cloud.available():
        return cloud
    preferred.probe()
    raise ASRError("no ASR engine available; run doctor --check and see docs/asr-profiles.md")
