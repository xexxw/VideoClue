"""Prepare the local ASR runtime for this source checkout."""
from __future__ import annotations

import argparse
import hashlib
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
import time
from urllib.error import URLError
from urllib.request import Request, urlopen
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
CRISP_SHA256 = "1ffe6eea9b1705f4585bd47fda83996a416e6918baac6f91bb2cd20350eb77a2"
CRISP_ALIGNER_FILE = "qwen3-forced-aligner-0.6b-q8_0.gguf"
CRISP_MODELS = (
    ("qwen3-asr-1.7b-q8_0.gguf", "cstr/qwen3-asr-1.7b-GGUF", 2506723200, b"GGUF"),
    (CRISP_ALIGNER_FILE, "cstr/qwen3-forced-aligner-0.6b-GGUF", 985594624, b"GGUF"),
    ("ggml-silero-v6.2.0.bin", "ggml-org/whisper-vad", 885098, b"lmgg"),
)
CN_PIP_INDEX = "https://pypi.tuna.tsinghua.edu.cn/simple"
CN_HF_ENDPOINT = "https://hf-mirror.com"
CN_GITHUB_MIRRORS = ("https://gh-proxy.com/", "https://ghfast.top/")
MLX_MODELS = (
    ("qwen3-asr-1.7b-mlx", "Qwen3-ASR-1.7B-8bit", "a8379a2e2f9e313c9292cdf1af4055ab56d50d55", 2463307541),
    ("qwen3-forced-aligner-mlx", "Qwen3-ForcedAligner-0.6B-8bit", "0e1a68e91d815300c7c9754b2a7639378b23db15", 1271924386),
)
ONNX_SIZES = {"conv_frontend.onnx": 44148281, "encoder.int8.onnx": 182491662,
              "decoder.int8.onnx": 755914231}
TOKENIZER_FILES = {"vocab.json", "merges.txt", "tokenizer_config.json"}


def resolve_mirror(flag: str | None = None) -> str:
    value = (flag or os.environ.get("VS_MIRROR", "")).strip().lower()
    return "cn" if value == "cn" else "official"


def pip_index_args(mirror: str) -> list[str]:
    custom = os.environ.get("VS_PIP_INDEX_URL", "").strip()
    index = custom or (CN_PIP_INDEX if mirror == "cn" else "")
    return ["-i", index] if index else []


def hf_env(mirror: str) -> dict[str, str]:
    env = {**os.environ, "HF_XET_CHUNK_CACHE_SIZE_BYTES": "0"}
    if mirror == "cn" and not env.get("HF_ENDPOINT"):
        env["HF_ENDPOINT"] = CN_HF_ENDPOINT
    return env


def github_candidates(url: str, mirror: str = "official") -> list[str]:
    candidates: list[str] = []
    custom = os.environ.get("VS_GITHUB_MIRROR", "").strip()
    if custom:
        prefix = custom if custom.endswith("/") else custom + "/"
        candidates.append(prefix + url)
    if mirror == "cn":
        for prefix in CN_GITHUB_MIRRORS:
            entry = prefix + url
            if entry not in candidates:
                candidates.append(entry)
    candidates.append(url)
    return candidates


def download_file(url: str, dest: Path, mirror: str = "official", timeout: int = 120) -> None:
    last_error: Exception | None = None
    for candidate in github_candidates(url, mirror):
        print(f"Downloading {candidate}", flush=True)
        start = time.monotonic()
        downloaded = 0
        last_log = start
        try:
            with urlopen(candidate, timeout=timeout) as source, dest.open("wb") as handle:
                while True:
                    chunk = source.read(262144)
                    if not chunk:
                        break
                    handle.write(chunk)
                    downloaded += len(chunk)
                    now = time.monotonic()
                    if now - last_log >= 5.0:
                        elapsed = max(0.001, now - start)
                        rate_kb = downloaded / 1024 / elapsed
                        print(f"  {downloaded / (1024 * 1024):.1f} MiB ({rate_kb:.0f} KiB/s)", flush=True)
                        last_log = now
            return
        except (OSError, URLError, TimeoutError) as exc:
            last_error = exc
            dest.unlink(missing_ok=True)
            print(f"  Mirror/source failed ({exc}); trying next...", flush=True)
    raise OSError(f"All download sources failed for {url}: {last_error}")


def python_supported(profile: str, version: tuple[int, int] | None = None) -> bool:
    ver = version or sys.version_info[:2]
    if profile in {"apple-silicon", "windows-cpu"}:
        return ver == (3, 12)
    return ver >= (3, 10)


def prepare_runtime(
    package: str | None,
    version: str | None,
    *,
    mirror: str = "official",
    extra_packages: tuple[str, ...] = (),
    env_dir: Path | None = None,
    require_py312: bool = True,
) -> Path:
    directory = env_dir or (ROOT / ".venv-asr-qwen")
    python = directory / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if not python.is_file():
        venv.EnvBuilder(with_pip=True).create(directory)
    version_check = (
        "import sys; sys.exit(sys.version_info[:2] != (3, 12))"
        if require_py312
        else "import sys; sys.exit(sys.version_info[:2] < (3, 10))"
    )
    if subprocess.run([str(python), "-c", version_check]).returncode:
        raise ValueError(f"Move the incompatible runtime aside and rerun setup: {directory}")
    specs = ["yt-dlp"]
    install_specs = ["yt-dlp[default]>=2025.1.1", *extra_packages]
    if package and version:
        specs.insert(0, f"{package}=={version}")
        install_specs.insert(0, f"{package}=={version}")
    elif package:
        install_specs.insert(0, package)
    installed_versions = (
        "from importlib.metadata import version; import sys; "
        "bad = False\n"
        "for arg in sys.argv[1:]:\n"
        "    if '==' in arg:\n"
        "        name, expected = arg.split('==', 1)\n"
        "        bad = bad or (version(name) != expected)\n"
        "    else:\n"
        "        version(arg)\n"
        "sys.exit(1 if bad else 0)"
    )
    need_install = bool(extra_packages) or bool(package and not version)
    if not need_install:
        probe = subprocess.run([str(python), "-c", installed_versions, *specs], capture_output=True)
        need_install = probe.returncode != 0
    if need_install:
        subprocess.run(
            [str(python), "-m", "pip", "install", "--no-cache-dir",
             *pip_index_args(mirror), *install_specs],
            check=True,
        )
    return python


def matches_size(path: Path, size: int) -> bool:
    return path.is_file() and path.stat().st_size == size


def prepare_mlx(python: Path, *, mirror: str = "official") -> None:
    env = hf_env(mirror)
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
                       env=env, check=True)
        if not matches_size(target / "model.safetensors", size):
            raise ValueError(f"Unexpected model size in {target}")


def onnx_ready(path: Path) -> bool:
    return all(matches_size(path / name, size) for name, size in ONNX_SIZES.items()) and all(
        (path / "tokenizer" / name).is_file() for name in TOKENIZER_FILES
    )


def prepare_onnx(*, mirror: str = "official") -> None:
    target = MODELS / "qwen3-asr-0.6b-onnx"
    if onnx_ready(target):
        print(f"Reusing {target}", flush=True)
        return
    if target.exists():
        raise ValueError(f"Existing ONNX model is incomplete. Move it aside and retry: {target}")
    url = f"https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/{ONNX_BUNDLE}.tar.bz2"
    with TemporaryDirectory(prefix=".onnx-", dir=MODELS) as tmp:
        bundle = Path(tmp) / "model.tar.bz2"
        download_file(url, bundle, mirror=mirror, timeout=120)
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


def verify_sha256(path: Path, expected: str) -> None:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    actual = digest.hexdigest().lower()
    if actual != expected.lower():
        path.unlink(missing_ok=True)
        raise ValueError(f"SHA-256 mismatch for {path.name}: expected {expected}, got {actual}")


def upsert_dotenv(entries: dict[str, str], env_path: Path | None = None) -> list[str]:
    """Append missing KEY=VALUE entries to .env without overwriting user-configured keys."""
    target = env_path or (ROOT / ".env")
    existing_text = target.read_text(encoding="utf-8-sig") if target.is_file() else ""
    existing_keys: set[str] = set()
    for line in existing_text.splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            existing_keys.add(stripped.split("=", 1)[0].strip().removeprefix("export ").strip())
    added: list[str] = []
    lines_to_add: list[str] = []
    for key, value in entries.items():
        if key not in existing_keys:
            lines_to_add.append(f"{key}={value}")
            added.append(key)
    if lines_to_add:
        prefix = "\n" if existing_text and not existing_text.endswith("\n") else ""
        target.write_text(existing_text + prefix + "\n".join(lines_to_add) + "\n", encoding="utf-8")
    return added


def prepare_crisp(*, mirror: str = "official") -> Path:
    """Download, verify SHA-256 and extract CrispASR Windows CUDA binary + DLLs into bin/crispasr/."""
    target = BIN / "crispasr"
    exe = target / "crispasr.exe"
    if exe.is_file():
        print(f"Reusing {exe}", flush=True)
        return exe
    BIN.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".crisp-", dir=BIN) as tmp:
        archive_path = Path(tmp) / "crispasr.zip"
        download_file(CRISP_RELEASE_URL, archive_path, mirror=mirror, timeout=120)
        verify_sha256(archive_path, CRISP_SHA256)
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


def hf_file_url(repo: str, filename: str, mirror: str = "official") -> str:
    endpoint = os.environ.get("HF_ENDPOINT", "").strip()
    if not endpoint:
        endpoint = CN_HF_ENDPOINT if mirror == "cn" else "https://huggingface.co"
    return f"{endpoint.rstrip('/')}/{repo}/resolve/main/{filename}"


_CONTENT_RANGE_RE = re.compile(r"^bytes\s+(\d+)-(\d+)/(\d+|\*)$", re.I)


def download_resumable(url: str, dest: Path, timeout: int = 120) -> None:
    """Download a large file via a .part staging file with strict Range/length validation."""
    part = dest.with_name(dest.name + ".part")
    offset = part.stat().st_size if part.is_file() else 0
    headers = {"User-Agent": "VideoClue-setup"}
    if offset > 0:
        headers["Range"] = f"bytes={offset}-"
    print(f"Downloading {url}" + (f" (resume from {offset / (1024 * 1024):.1f} MiB)" if offset else ""), flush=True)
    req = Request(url, headers=headers)
    start = time.monotonic()
    last_log = start
    with urlopen(req, timeout=timeout) as source:
        status = getattr(source, "status", 200)
        resp_headers = getattr(source, "headers", None)
        raw_cl = resp_headers.get("Content-Length") if resp_headers else None
        raw_cr = resp_headers.get("Content-Range") if resp_headers else None
        expected_len: int | None = None
        if raw_cl is not None:
            try:
                expected_len = int(str(raw_cl).strip())
            except ValueError as exc:
                raise OSError(f"invalid Content-Length for {dest.name}: {raw_cl!r}") from exc
        expected_total: int | None = None
        if status == 206 and offset > 0:
            match = _CONTENT_RANGE_RE.match(str(raw_cr or "").strip())
            if not match:
                part.unlink(missing_ok=True)
                raise OSError(f"resume failed for {dest.name}: missing or invalid Content-Range ({raw_cr!r})")
            range_start, range_end = int(match.group(1)), int(match.group(2))
            if range_start != offset or range_end < range_start:
                part.unlink(missing_ok=True)
                raise OSError(
                    f"resume offset mismatch for {dest.name}: expected {offset}, got Content-Range={raw_cr!r}"
                )
            range_span = range_end - range_start + 1
            if expected_len is not None and expected_len != range_span:
                part.unlink(missing_ok=True)
                raise OSError(
                    f"resume length mismatch for {dest.name}: Content-Length={expected_len}, Content-Range={raw_cr!r}"
                )
            if match.group(3) == "*":
                part.unlink(missing_ok=True)
                raise OSError(f"resume failed for {dest.name}: unknown total length in Content-Range={raw_cr!r}")
            expected_total = int(match.group(3))
            if range_end + 1 != expected_total:
                part.unlink(missing_ok=True)
                raise OSError(
                    f"resume incomplete range for {dest.name}: Content-Range={raw_cr!r}"
                )
            expected_len = range_span
            mode = "ab"
            base = offset
        elif status == 200:
            mode = "wb"
            base = 0
        else:
            raise OSError(f"unexpected HTTP status {status} for {dest.name}")

        received = 0
        with part.open(mode) as handle:
            while True:
                chunk = source.read(262144)
                if not chunk:
                    break
                handle.write(chunk)
                received += len(chunk)
                now = time.monotonic()
                if now - last_log >= 5.0:
                    elapsed = max(0.001, now - start)
                    rate_kb = received / 1024 / elapsed
                    print(f"  {(base + received) / (1024 * 1024):.1f} MiB ({rate_kb:.0f} KiB/s)", flush=True)
                    last_log = now

    if expected_len is not None and received != expected_len:
        raise OSError(f"incomplete download for {dest.name}: received {received} of {expected_len} bytes")
    if received == 0 and (expected_len is None or expected_len > 0):
        raise OSError(f"empty download for {dest.name}")
    if expected_total is not None and part.stat().st_size != expected_total:
        raise OSError(
            f"incomplete file size for {dest.name}: have {part.stat().st_size} of {expected_total} bytes"
        )
    part.replace(dest)


def crisp_model_valid(path: Path, expected_size: int, magic: bytes) -> bool:
    if not matches_size(path, expected_size):
        return False
    try:
        with path.open("rb") as handle:
            return handle.read(len(magic)) == magic
    except OSError:
        return False


def prepare_crisp_models(
    *,
    mirror: str = "official",
    cache_dir: Path | None = None,
    env_path: Path | None = None,
) -> Path:
    """Pre-download CrispASR GGUF + Silero VAD models (using hf-mirror when mirror='cn')."""
    target = cache_dir or (MODELS / "crispasr")
    target.mkdir(parents=True, exist_ok=True)
    for filename, repo, expected_size, magic in CRISP_MODELS:
        dest = target / filename
        if crisp_model_valid(dest, expected_size, magic):
            print(f"Reusing {dest}", flush=True)
            continue
        if dest.is_file():
            print(f"Replacing invalid cached model {dest}", flush=True)
            dest.unlink(missing_ok=True)
        download_resumable(hf_file_url(repo, filename, mirror), dest, timeout=120)
        if not crisp_model_valid(dest, expected_size, magic):
            dest.unlink(missing_ok=True)
            raise ValueError(f"Unexpected model size or header in {dest}")
    defaults = {"VS_CRISP_ALIGNER": CRISP_ALIGNER_FILE}
    if mirror == "cn":
        defaults["HF_ENDPOINT"] = CN_HF_ENDPOINT
    added = upsert_dotenv(defaults, env_path=env_path)
    if added:
        print(f"Updated .env with: {', '.join(added)}", flush=True)
    return target


def prepare_cuda_whisper(*, mirror: str = "official") -> Path:
    """Fast PyPI/HF-only CUDA GPU setup (bypasses large GitHub Release archives)."""
    python = prepare_runtime(
        "faster-whisper", None, mirror=mirror,
        extra_packages=("nvidia-cublas-cu12", "nvidia-cuda-runtime-cu12"),
        env_dir=ROOT / ".venv-asr",
        require_py312=False,
    )
    defaults = {
        "VS_ASR_ENGINE": "faster-whisper",
        "VS_FASTER_DEVICE": "cuda",
        "VS_FASTER_MODEL": "medium",
    }
    if mirror == "cn":
        defaults["HF_ENDPOINT"] = CN_HF_ENDPOINT
    added = upsert_dotenv(defaults)
    if added:
        print(f"Updated .env with: {', '.join(added)}", flush=True)
    return python


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "profile", nargs="?", default="auto",
        choices=("auto", "apple-silicon", "windows-cpu", "windows-nvidia", "windows-cuda-whisper"),
        help="target ASR hardware profile (default: auto-detect)",
    )
    parser.add_argument(
        "--mirror", choices=("official", "cn"), default=None,
        help="use 'cn' for Mainland China mirrors (Tsinghua PyPI, hf-mirror, GitHub proxy)",
    )
    args = parser.parse_args()
    mirror = resolve_mirror(args.mirror)
    profile = recommended_profile() if args.profile == "auto" else args.profile
    host = (platform.system(), platform.machine().lower())
    if profile == "apple-silicon":
        supported = host == ("Darwin", "arm64")
    else:
        supported = host in {("Windows", "amd64"), ("Windows", "x86_64")}
    if not supported or not python_supported(profile):
        req = "Python 3.12" if profile in {"apple-silicon", "windows-cpu"} else "Python 3.10+"
        parser.error(f"Use native {req} on Apple Silicon or Windows x64 for the selected profile.")
    os.chdir(ROOT)
    try:
        if not shutil.which(load_settings().ffmpeg_bin):
            raise ValueError("FFmpeg is required. See docs/asr-profiles.md for installation.")
        MODELS.mkdir(exist_ok=True)
        if profile == "apple-silicon":
            prepare_mlx(prepare_runtime("mlx-audio", "0.6.7", mirror=mirror), mirror=mirror)
        elif profile == "windows-cuda-whisper":
            if not hardware()["nvidia_gpus"]:
                raise ValueError("NVIDIA GPU not visible to nvidia-smi; install/update NVIDIA driver first.")
            prepare_cuda_whisper(mirror=mirror)
        elif profile == "windows-nvidia":
            if not hardware()["nvidia_gpus"]:
                raise ValueError("NVIDIA GPU not visible to nvidia-smi; install/update NVIDIA driver first.")
            prepare_runtime(None, None, mirror=mirror, require_py312=False)
            prepare_crisp(mirror=mirror)
            prepare_crisp_models(mirror=mirror)
        else:
            prepare_runtime("sherpa-onnx", "2.0.3", mirror=mirror)
            prepare_onnx(mirror=mirror)
    except (OSError, ValueError, tarfile.TarError, zipfile.BadZipFile, subprocess.CalledProcessError) as exc:
        print(f"ASR setup stopped: {exc}", file=sys.stderr)
        return 1
    print(f"Runtime prepared ({profile}, mirror={mirror}). Run python -m vs_core doctor --check and transcribe a local file.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
