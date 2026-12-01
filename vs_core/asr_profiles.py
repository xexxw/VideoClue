"""Published ASR presets and read-only hardware discovery."""
from __future__ import annotations

from datetime import date, datetime
from functools import lru_cache
import json
import os
import platform
from pathlib import Path
import shutil
import subprocess
import sys
import urllib.error
import urllib.request

BASELINE_REVIEWED_ON = "2026-11-23"
REVIEW_INTERVAL_DAYS = 30

PROFILES = {
    "apple-silicon": {
        "engine": "qwen-mlx",
        "hardware": "Apple Silicon Mac (16 GB+ unified memory recommended)",
        "model": "mlx-community/Qwen3-ASR-1.7B-8bit",
        "aligner": "mlx-community/Qwen3-ForcedAligner-0.6B-8bit",
        "timestamps": "word-aligned subtitle cues",
        "runtime": "mlx-audio 0.6.7",
        "runtime_repo": "Neywa-Labs/mlx-audio",
        "runtime_version": "0.6.7",
        "source": "https://github.com/Neywa-Labs/mlx-audio/tree/main/mlx_audio/stt/models/qwen3_asr",
    },
    "windows-cpu": {
        "engine": "qwen-onnx",
        "hardware": "Windows x64 CPU (16 GB+ RAM recommended)",
        "model": "sherpa-onnx-qwen3-asr-0.6B-int8-2026-03-25",
        "threads": 4,
        "timestamps": "speech-window boundaries",
        "runtime": "sherpa-onnx 2.0.3 (CPU)",
        "runtime_repo": "k2-fsa/sherpa-onnx",
        "runtime_version": "2.0.3",
        "source": "https://k2-fsa.github.io/sherpa/onnx/qwen3-asr/pretrained.html",
    },
    "windows-nvidia": {
        "engine": "qwen-crisp",
        "hardware": "Windows x64 + NVIDIA CUDA GPU (8 GB+ VRAM recommended)",
        "model": "qwen3-1.7b",
        "quant": "q8_0",
        "aligner": "qwen3-forced-aligner",
        "timestamps": "word-aligned subtitle cues",
        "runtime": "CrispASR v0.8.55 CUDA",
        "runtime_repo": "CrispStrobe/CrispASR",
        "runtime_version": "0.8.55",
        "source": "https://github.com/CrispStrobe/CrispASR/releases/tag/v0.8.55",
    },
}

RESEARCH_SOURCES = {
    "qwen_weights": "https://huggingface.co/Qwen",
    "qwen_releases": "https://github.com/QwenLM/Qwen3-ASR",
    "cloud_catalog": "https://docs.qwencloud.com/models/model-list-speech-recognition",
    "mlx_audio": "https://github.com/Neywa-Labs/mlx-audio/releases",
    "sherpa_onnx": "https://github.com/k2-fsa/sherpa-onnx/releases",
    "crispasr": "https://github.com/CrispStrobe/CrispASR/releases",
    "funasr": "https://github.com/modelscope/FunASR/releases",
    "mlx_community_stt": "https://huggingface.co/mlx-community",
    "open_asr_leaderboard": "https://huggingface.co/spaces/hf-audio/open_asr_leaderboard",
}

UPSTREAM_REPOS = {
    "qwen_asr": {"repo": "QwenLM/Qwen3-ASR", "current": "baseline-2026-11-23"},
    "mlx_audio": {"repo": "Neywa-Labs/mlx-audio", "current": PROFILES["apple-silicon"]["runtime_version"]},
    "sherpa_onnx": {"repo": "k2-fsa/sherpa-onnx", "current": PROFILES["windows-cpu"]["runtime_version"]},
    "crispasr": {"repo": "CrispStrobe/CrispASR", "current": PROFILES["windows-nvidia"]["runtime_version"]},
    "funasr": {"repo": "modelscope/FunASR", "current": "reference"},
}


def _host_specs() -> tuple[str | None, float | None]:
    cpu = platform.processor() or None
    memory = None
    try:
        if sys.platform == "win32":
            import ctypes
            import winreg

            class MemoryStatus(ctypes.Structure):
                _fields_ = [("length", ctypes.c_uint32), ("load", ctypes.c_uint32)] + [
                    (field, ctypes.c_uint64) for field in
                    ("total_phys", "avail_phys", "total_page", "avail_page",
                     "total_virtual", "avail_virtual", "avail_extended")
                ]

            status = MemoryStatus()
            status.length = ctypes.sizeof(status)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                memory = status.total_phys
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                                r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as key:
                cpu = winreg.QueryValueEx(key, "ProcessorNameString")[0].strip()
        elif sys.platform == "darwin":
            def sysctl(name: str) -> str:
                return subprocess.check_output(["/usr/sbin/sysctl", "-n", name], text=True,
                                               stderr=subprocess.DEVNULL, timeout=3).strip()

            cpu = sysctl("machdep.cpu.brand_string") or cpu
            memory = int(sysctl("hw.memsize"))
        elif hasattr(os, "sysconf"):
            memory = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return cpu, round(memory / 2**30, 1) if memory and memory > 0 else None


@lru_cache(maxsize=1)
def hardware() -> dict:
    devices = []
    smi = None
    if sys.platform == "win32":
        system_smi = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "nvidia-smi.exe"
        smi = shutil.which("nvidia-smi") or (str(system_smi) if system_smi.is_file() else None)
    elif sys.platform.startswith("linux"):
        smi = shutil.which("nvidia-smi")
    if smi:
        try:
            probe = subprocess.run(
                [smi, "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"],
                capture_output=True, encoding="utf-8", errors="replace", timeout=4,
            )
            if probe.returncode == 0:
                for line in probe.stdout.splitlines():
                    name, sep, size = line.rpartition(",")
                    if sep and size.strip().isdigit():
                        devices.append({"name": name.strip(), "vram_mib": int(size)})
        except (OSError, subprocess.SubprocessError):
            pass
    cpu, ram = _host_specs()
    return {
        "platform": sys.platform,
        "cpu": cpu,
        "ram_gib": ram,
        "architecture": platform.machine(),
        "logical_cpus": os.cpu_count(),
        "nvidia_gpus": devices,
    }


def recommended_profile(info: dict | None = None) -> str:
    info = hardware() if info is None else info
    if info["platform"] == "darwin" and info["architecture"].lower() == "arm64":
        return "apple-silicon"
    if (info["platform"] == "win32" or str(info["platform"]).startswith("linux")) and any(
        gpu["vram_mib"] >= 6000 for gpu in info["nvidia_gpus"]
    ):
        return "windows-nvidia"
    return "windows-cpu"


def baseline_freshness(today: date | None = None) -> dict:
    now = today or date.today()
    reviewed = datetime.strptime(BASELINE_REVIEWED_ON, "%Y-%m-%d").date()
    days = max(0, (now - reviewed).days)
    return {
        "baseline_reviewed_on": BASELINE_REVIEWED_ON,
        "days_since_review": days,
        "review_due": days >= REVIEW_INTERVAL_DAYS,
    }


def _norm_ver(tag: str) -> str:
    return (tag or "").strip().lstrip("vV")


def check_upstream_updates(timeout: int = 8) -> dict:
    """Lightweight stdlib-only check against GitHub Releases for tracked ASR runtimes."""
    results: dict[str, dict] = {}
    updates_found = 0
    for key, spec in UPSTREAM_REPOS.items():
        repo = spec["repo"]
        current = spec["current"]
        url = f"https://api.github.com/repos/{repo}/releases/latest"
        req = urllib.request.Request(
            url,
            headers={
                "Accept": "application/vnd.github+json",
                "User-Agent": "VideoClue-UpdateCheck",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8", "replace"))
            latest = str(data.get("tag_name") or data.get("name") or "").strip()
            published = str(data.get("published_at") or "")[:10]
            has_update = bool(
                latest and current not in {"reference", ""}
                and not current.startswith("baseline-")
                and _norm_ver(latest) != _norm_ver(current)
            )
            if has_update:
                updates_found += 1
            results[key] = {
                "repo": repo,
                "current": current,
                "latest": latest,
                "published_at": published,
                "has_update": has_update,
                "url": data.get("html_url") or f"https://github.com/{repo}/releases",
                "checked": True,
            }
        except (urllib.error.URLError, OSError, ValueError, TimeoutError) as exc:
            results[key] = {
                "repo": repo,
                "current": current,
                "checked": False,
                "error": str(exc)[:160],
                "url": f"https://github.com/{repo}/releases",
            }
    return {
        **baseline_freshness(),
        "updates_found": updates_found,
        "components": results,
        "next_step": (
            "Use the agent's web search with research_sources and skills/videoclue/references/asr_selection.md "
            "to evaluate newer model families (e.g., Qwen4-ASR, SenseVoice, Whisper/Parakeet) before switching."
        ),
    }


def profile_report(configured: str = "auto") -> dict:
    info = hardware()
    detected = recommended_profile(info)
    freshness = baseline_freshness()
    return {
        "hardware": info,
        "configured_profile": configured,
        "recommended_profile": detected,
        "profiles": PROFILES,
        **freshness,
        "research_sources": RESEARCH_SOURCES,
        "research_instruction": "Use check_asr_updates for tracked runtime releases and the client's web search "
                                "to verify newer downloadable ASR weights, platform/runtime support and timestamps "
                                "before proposing an upgrade.",
    }


def timing_for_engine(name: str | None) -> str:
    if name == "qwen-onnx":
        return "speech-window"
    if name in {"qwen-mlx", "qwen-crisp"}:
        return "aligned-cue"
    return "cue"
