"""Published ASR presets and read-only hardware discovery."""
from __future__ import annotations

from functools import lru_cache
import os
import platform
from pathlib import Path
import shutil
import subprocess
import sys

PROFILES = {
    "apple-silicon": {
        "engine": "qwen-mlx",
        "hardware": "Apple Silicon, tested on M4 with 24 GB",
        "model": "mlx-community/Qwen3-ASR-1.7B-8bit",
        "aligner": "mlx-community/Qwen3-ForcedAligner-0.6B-8bit",
        "timestamps": "word-aligned subtitle cues",
        "runtime": "mlx-audio 0.6.7",
        "source": "https://github.com/Neywa-Labs/mlx-audio/tree/main/mlx_audio/stt/models/qwen3_asr",
    },
    "windows-cpu": {
        "engine": "qwen-onnx",
        "hardware": "Ryzen 7 8745H, 32 GB, or another x64 CPU",
        "model": "sherpa-onnx-qwen3-asr-0.6B-int8-2026-03-25",
        "threads": 4,
        "timestamps": "speech-window boundaries",
        "runtime": "sherpa-onnx 2.0.3 (CPU)",
        "source": "https://k2-fsa.github.io/sherpa/onnx/qwen3-asr/pretrained.html",
    },
    "windows-nvidia": {
        "engine": "qwen-crisp",
        "hardware": "Ryzen 5 7500F + NVIDIA RTX 4070 SUPER 12 GB, 32 GB RAM",
        "model": "qwen3-1.7b",
        "quant": "q8_0",
        "aligner": "qwen3-forced-aligner",
        "timestamps": "word-aligned subtitle cues",
        "runtime": "CrispASR v0.8.55 CUDA",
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
    if info["platform"] == "win32" and any(
        gpu["vram_mib"] >= 8192 for gpu in info["nvidia_gpus"]
    ):
        return "windows-nvidia"
    return "windows-cpu"


def profile_report(configured: str = "auto") -> dict:
    info = hardware()
    detected = recommended_profile(info)
    return {
        "hardware": info,
        "configured_profile": configured,
        "recommended_profile": detected,
        "profiles": PROFILES,
        "baseline_reviewed_on": "2026-11-23",
        "research_sources": RESEARCH_SOURCES,
        "research_instruction": "Use the client's web search to verify newer downloadable ASR weights, "
                                "platform/runtime support and timestamps before proposing an upgrade.",
    }


def timing_for_engine(name: str | None) -> str:
    if name == "qwen-onnx":
        return "speech-window"
    if name in {"qwen-mlx", "qwen-crisp"}:
        return "aligned-cue"
    return "cue"
