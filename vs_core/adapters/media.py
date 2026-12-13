"""External yt-dlp / ffmpeg helpers shared by all platform adapters."""
from __future__ import annotations

import shutil
import subprocess
import tempfile
from pathlib import Path

from ..config import Settings
from ..errors import ASRError, SourceError


def _run(argv: list[str], timeout: int = 180) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(argv, capture_output=True, encoding="utf-8", errors="replace", timeout=timeout, check=False)
    except FileNotFoundError as exc:
        raise SourceError("external binary not found", binary=argv[0]) from exc
    except subprocess.TimeoutExpired as exc:
        raise SourceError("external command timed out", binary=argv[0], timeout=timeout) from exc


def ytdlp(settings: Settings, args: list[str], timeout: int = 180,
          allow_nonzero: bool = False) -> str:
    binary = shutil.which(settings.ytdlp_bin)
    if not binary:
        raise SourceError("yt-dlp not installed or not on PATH", binary=settings.ytdlp_bin)
    ffmpeg = shutil.which(settings.ffmpeg_bin)
    location = ["--ffmpeg-location", ffmpeg] if ffmpeg else []
    js = ["--js-runtimes", settings.ytdlp_js_runtime] if settings.ytdlp_js_runtime else []
    # yt-dlp writes its jar on exit. Never mutate the user's exported cookies.
    argv = [binary, "--ignore-config", "--no-warnings", "--encoding", "utf-8",
            *location, *js, *args]
    if "--cookies" in argv:
        index = argv.index("--cookies") + 1
        if index >= len(argv):
            raise SourceError("Cookie 参数缺失文件路径", stage="resolve", retryable=False)
        with tempfile.TemporaryDirectory() as tmp:
            jar = Path(tmp) / "cookies.txt"
            try:
                shutil.copyfile(Path(argv[index]).expanduser(), jar)
            except OSError as exc:
                raise SourceError("无法读取 Cookie 文件，请检查文件路径和权限", stage="resolve", retryable=False) from exc
            argv[index] = str(jar)
            proc = _run(argv, timeout)
    else:
        proc = _run(argv, timeout)
    if proc.returncode != 0 and not allow_nonzero:
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()[-3:]
        raise SourceError("yt-dlp failed", detail=" | ".join(detail))
    return proc.stdout


def download_audio(
    settings: Settings,
    url: str,
    dest: Path,
    extra_args: list[str] | None = None,
    cookies_file: Path | None = None,
) -> Path:
    """Download the compressed audio stream and normalize it exactly once."""
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    cmd = ["-f", "bestaudio/best", "--no-playlist", "--no-simulate", "-o",
           str(dest.with_name("source.%(ext)s")), "--print", "after_move:filepath"]
    cookie_path = Path(cookies_file).expanduser() if cookies_file else (
        Path(settings.yt_cookies_file).expanduser() if settings.yt_cookies_file else None
    )
    if cookie_path and cookie_path.exists():
        cmd += ["--cookies", str(cookie_path)]
    cmd += extra_args or []
    try:
        output = ytdlp(settings, [*cmd, "--", url], timeout=300).strip().splitlines()
        produced = Path(output[-1]) if output else None
        if not produced or not produced.is_file() or not produced.stat().st_size:
            raise ASRError("yt-dlp produced no audio file")
        return normalize_audio(settings, produced, dest)
    finally:
        for candidate in dest.parent.glob("source.*"):
            candidate.unlink(missing_ok=True)


def normalize_audio(settings: Settings, source: Path, dest: Path) -> Path:
    ffmpeg = shutil.which(settings.ffmpeg_bin)
    if not ffmpeg:
        raise ASRError("ffmpeg not found", binary=settings.ffmpeg_bin)
    proc = _run([
        ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
        "-protocol_whitelist", "file,pipe", "-i", str(source),
        "-map", "0:a:0", "-vn", "-ar", "16000", "-ac", "1",
        "-c:a", "pcm_s16le", str(dest),
    ], timeout=300)
    if proc.returncode != 0 or not dest.is_file() or dest.stat().st_size <= 44:
        raise ASRError("ffmpeg audio normalization failed", detail=(proc.stderr or "")[-350:])
    return dest


def capture_frame(settings: Settings, source: Path, seconds: float, dest: Path) -> Path:
    """Extract a single keyframe image at `seconds` using the existing ffmpeg binary."""
    ffmpeg = shutil.which(settings.ffmpeg_bin)
    if not ffmpeg:
        raise SourceError("ffmpeg not found", binary=settings.ffmpeg_bin)
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    ts = f"{max(0.0, float(seconds)):.3f}"
    proc = _run([
        ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
        "-ss", ts, "-i", str(source),
        "-frames:v", "1", "-q:v", "2", str(dest),
    ], timeout=60)
    if proc.returncode != 0 or not dest.is_file() or dest.stat().st_size == 0:
        raise SourceError("ffmpeg frame capture failed", detail=(proc.stderr or "")[-350:])
    return dest


def fetch_subtitle_files(
    settings: Settings, url: str, workdir: Path, langs: str,
    cookies_file: Path | None = None,
) -> list[Path]:
    workdir.mkdir(parents=True, exist_ok=True)
    for stale in workdir.glob("cap*.srt"):
        try:
            stale.unlink()
        except OSError:
            pass
    template = str(workdir / "cap.%(ext)s")
    args = [
        "--skip-download", "--write-subs", "--write-auto-subs",
        "--sub-langs", langs, "--convert-subs", "srt",
        "-o", template, "--force-overwrites", "--no-playlist",
    ]
    cookie_path = Path(cookies_file).expanduser() if cookies_file else (
        Path(settings.yt_cookies_file).expanduser() if settings.yt_cookies_file else None
    )
    if cookie_path and Path(cookie_path).exists():
        args += ["--cookies", str(cookie_path)]
    args.append(url)
    ytdlp(settings, args, timeout=180, allow_nonzero=True)
    produced = sorted(p for p in workdir.glob("cap*.srt") if p.stat().st_size > 0)
    if not produced:
        raise SourceError("yt-dlp produced no subtitle file", url=url)
    return produced
