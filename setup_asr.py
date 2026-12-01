"""Prepare the local ASR runtime for this source checkout."""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
from urllib.request import urlopen
import venv
import zipfile

from vs_core.asr_profiles import hardware, recommended_profile
from vs_core.config import load_settings

ROOT = Path(__file__).resolve().parent
MODELS = ROOT / ".models"
BIN = ROOT / "bin"
ONNX_BUNDLE = "sherpa-onnx-qwen3-asr-0.6B-int8-2026-03-25"
CRISP_RELEASE_URL = (
    "https://github.com/CrispStrobe/CrispASR/releases/download/v0.8.55/"
    "crispasr-windows-x86_64-cuda.zip"
)
MLX_MODELS = (
    ("qwen3-asr-1.7b-mlx", "Qwen3-ASR-1.7B-8bit", "a8379a2e2f9e313c9292cdf1af4055ab56d50d55", 2463307541),
    ("qwen3-forced-aligner-mlx", "Qwen3-ForcedAligner-0.6B-8bit", "0e1a68e91d815300c7c9754b2a7639378b23db15", 1271924386),
)
ONNX_SIZES = {"conv_frontend.onnx": 44148281, "encoder.int8.onnx": 182491662,
              "decoder.int8.onnx": 755914231}
TOKENIZER_FILES = {"vocab.json", "merges.txt", "tokenizer_config.json"}


def prepare_runtime(package: str | None, version: str | None) -> Path:
    directory = ROOT / ".venv-asr-qwen"
    python = directory / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if not python.is_file():
        venv.EnvBuilder(with_pip=True).create(directory)
    if subprocess.run([str(python), "-c",
                       "import sys; sys.exit(sys.version_info[:2] != (3, 12))"]).returncode:
        raise ValueError(f"Move the incompatible runtime aside and rerun setup: {directory}")
    specs = ["yt-dlp==2026.10.26"]
    install_specs = ["yt-dlp[default]==2026.10.26"]
    if package and version:
        specs.insert(0, f"{package}=={version}")
        install_specs.insert(0, f"{package}=={version}")
    installed_versions = (
        "from importlib.metadata import version; import sys; "
        "packages = (argument.split('==') for argument in sys.argv[1:]); "
        "sys.exit(any(version(name) != expected for name, expected in packages))"
    )
    probe = subprocess.run([str(python), "-c", installed_versions, *specs], capture_output=True)
    if probe.returncode:
        subprocess.run([str(python), "-m", "pip", "install", "--no-cache-dir", *install_specs], check=True)
    return python


def matches_size(path: Path, size: int) -> bool:
    return path.is_file() and path.stat().st_size == size


def prepare_mlx(python: Path) -> None:
    for directory, repo, revision, size in MLX_MODELS:
        target = MODELS / directory
        if matches_size(target / "model.safetensors", size) and all(
            (target / name).is_file() for name in TOKENIZER_FILES | {"config.json"}
        ):
            print(f"Reusing {target}", flush=True)
            continue
        subprocess.run([str(python), "-c",
                        "from huggingface_hub import snapshot_download; import sys; "
                        "snapshot_download(sys.argv[1], revision=sys.argv[2], local_dir=sys.argv[3])",
                        "mlx-community/" + repo, revision, str(target)],
                       env={**os.environ, "HF_XET_CHUNK_CACHE_SIZE_BYTES": "0"}, check=True)
        if not matches_size(target / "model.safetensors", size):
            raise ValueError(f"Unexpected model size in {target}")


def onnx_ready(path: Path) -> bool:
    return all(matches_size(path / name, size) for name, size in ONNX_SIZES.items()) and all(
        (path / "tokenizer" / name).is_file() for name in TOKENIZER_FILES
    )


def prepare_onnx() -> None:
    target = MODELS / "qwen3-asr-0.6b-onnx"
    if onnx_ready(target):
        print(f"Reusing {target}", flush=True)
        return
    if target.exists():
        raise ValueError(f"Existing ONNX model is incomplete. Move it aside and retry: {target}")
    url = f"https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/{ONNX_BUNDLE}.tar.bz2"
    print(f"Downloading {url}", flush=True)
    with TemporaryDirectory(prefix=".onnx-", dir=MODELS) as tmp:
        bundle = Path(tmp) / "model.tar.bz2"
        with urlopen(url, timeout=60) as source, bundle.open("wb") as dest:
            shutil.copyfileobj(source, dest)
        payload = Path(tmp) / "payload"
        (payload / "tokenizer").mkdir(parents=True)
        wanted = set(ONNX_SIZES) | {f"tokenizer/{name}" for name in TOKENIZER_FILES}
        with tarfile.open(bundle, mode="r|bz2") as archive:
            for member in archive:
                name = member.name.removeprefix("./").removeprefix(ONNX_BUNDLE + "/")
                if name in wanted and member.isfile():
                    with archive.extractfile(member) as source, (payload / name).open("wb") as dest:
                        shutil.copyfileobj(source, dest)
        if not onnx_ready(payload):
            raise ValueError("ONNX archive did not contain the expected model files")
        payload.rename(target)


def prepare_crisp() -> Path:
    """Download and extract CrispASR Windows CUDA binary + DLLs into bin/crispasr/."""
    target = BIN / "crispasr"
    exe = target / "crispasr.exe"
    if exe.is_file():
        print(f"Reusing {exe}", flush=True)
        return exe
    BIN.mkdir(parents=True, exist_ok=True)
    print(f"Downloading {CRISP_RELEASE_URL}", flush=True)
    with TemporaryDirectory(prefix=".crisp-", dir=BIN) as tmp:
        archive_path = Path(tmp) / "crispasr.zip"
        with urlopen(CRISP_RELEASE_URL, timeout=120) as source, archive_path.open("wb") as dest:
            shutil.copyfileobj(source, dest)
        payload = Path(tmp) / "payload"
        payload.mkdir()
        root_resolved = payload.resolve()
        with zipfile.ZipFile(archive_path) as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                rel = Path(info.filename)
                if rel.is_absolute() or ".." in rel.parts:
                    continue
                out_path = (payload / rel).resolve()
                if not out_path.is_relative_to(root_resolved):
                    continue
                out_path.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info) as src, out_path.open("wb") as dst:
                    shutil.copyfileobj(src, dst)
        found = next(payload.rglob("crispasr.exe"), None)
        if not found:
            raise ValueError("CrispASR archive did not contain crispasr.exe")
        if target.exists():
            shutil.rmtree(target)
        found.parent.rename(target)
    return target / "crispasr.exe"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "profile", nargs="?", default="auto",
        choices=("auto", "apple-silicon", "windows-cpu", "windows-nvidia"),
        help="target ASR hardware profile (default: auto-detect)",
    )
    args = parser.parse_args()
    profile = recommended_profile() if args.profile == "auto" else args.profile
    host = (platform.system(), platform.machine().lower())
    if profile == "apple-silicon":
        supported = host == ("Darwin", "arm64")
    else:
        supported = host in {("Windows", "amd64"), ("Windows", "x86_64")}
    if not supported or sys.version_info[:2] != (3, 12):
        parser.error("Use native Python 3.12 on Apple Silicon or Windows x64 for the selected profile.")
    os.chdir(ROOT)
    try:
        if not shutil.which(load_settings().ffmpeg_bin):
            raise ValueError("FFmpeg is required. See docs/asr-profiles.md for installation.")
        MODELS.mkdir(exist_ok=True)
        if profile == "apple-silicon":
            prepare_mlx(prepare_runtime("mlx-audio", "0.6.7"))
        elif profile == "windows-nvidia":
            if not hardware()["nvidia_gpus"]:
                raise ValueError("NVIDIA GPU not visible to nvidia-smi; install/update NVIDIA driver first.")
            prepare_runtime(None, None)
            prepare_crisp()
        else:
            prepare_runtime("sherpa-onnx", "2.0.3")
            prepare_onnx()
    except (OSError, ValueError, tarfile.TarError, zipfile.BadZipFile, subprocess.CalledProcessError) as exc:
        print(f"ASR setup stopped: {exc}", file=sys.stderr)
        return 1
    print(f"Runtime prepared ({profile}). Run python -m vs_core doctor --check and transcribe a local file.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
