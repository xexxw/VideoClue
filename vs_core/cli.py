"""Command-line entry point."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import __version__
from .asr_profiles import check_upstream_updates, profile_report
from .config import Settings, dotenv_path, load_settings, probe_environment
from .errors import VideoSeekError


def out(data) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def _redacted(settings: Settings) -> dict:
    """Dump effective config without ever printing credentials."""
    return {
        "root": str(settings.root),
        "data_dir": str(settings.data_dir),
        "db_path": str(settings.db_path),
        "host": settings.host,
        "port": settings.port,
        "llm_base_url": settings.llm_base_url,
        "llm_api_key": "***" if settings.llm_api_key else "",
        "llm_model": settings.llm_model,
        "llm_timeout": settings.llm_timeout,
        "asr_engine": settings.asr_engine,
        "asr_model": settings.asr_model,
        "asr_base_url": settings.asr_base_url,
        "asr_api_key": "***" if settings.asr_api_key else "",
        "asr_max_mb": settings.asr_max_mb,
        "asr_split_minutes": settings.asr_split_minutes,
        "bili_sessdata": "***" if settings.bili_sessdata else "",
        "bili_cookies_file": settings.bili_cookies_file,
        "yt_cookies_file": settings.yt_cookies_file,
        "ytdlp_bin": settings.ytdlp_bin,
        "ffmpeg_bin": settings.ffmpeg_bin,
        "http_timeout": settings.http_timeout,
        "dotenv": str(dotenv_path()) if dotenv_path() else None,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="videoclue", description="Video link -> subtitles -> timestamped summaries")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="cmd", required=True)

    ap = sub.add_parser("asr-profiles", help="show hardware, ASR presets and sources for update research")
    ap.add_argument("--check-updates", action="store_true",
                    help="also check upstream GitHub releases for tracked ASR runtimes")
    sub.add_parser("serve", help="start the local web API and UI")
    doctor = sub.add_parser("doctor", help="show capabilities and environment warnings")
    doctor.add_argument("--settings", action="store_true", help="also print the effective (redacted) config")
    doctor.add_argument("--check", action="store_true", help="actively probe binaries, ASR engine and config")
    doctor.add_argument("--require-video", action="store_true",
                        help="probe and exit 1 unless FFmpeg, yt-dlp and local ASR are ready")
    doctor.add_argument("--online", action="store_true",
                        help="with --check, also verify remote LLM/Bilibili credentials over the network")

    p = sub.add_parser("process", help="process a video or collection URL")
    p.add_argument("url")
    p.add_argument("--force", action="store_true")
    p.add_argument("--summarize", action="store_true")
    p.add_argument("--level", default="balanced", choices=["brief", "balanced", "detailed"])

    disc = sub.add_parser("discover", help="discover candidate videos from an UP space, channel or playlist")
    disc.add_argument("url")
    disc.add_argument("--limit", type=int, default=30)
    disc.add_argument("--since", default=None, help="earliest publish date YYYY-MM-DD")
    disc.add_argument("--min-duration", type=float, default=None)
    disc.add_argument("--max-duration", type=float, default=None)

    bimp = sub.add_parser("batch-import", help="import a list of filtered video URLs")
    bimp.add_argument("urls", nargs="+")
    bimp.add_argument("--collection-title", default="")
    bimp.add_argument("--subtitle-only", action="store_true")
    bimp.add_argument("--force", action="store_true")
    bimp.add_argument("--summarize", action="store_true")
    bimp.add_argument("--level", default="balanced", choices=["brief", "balanced", "detailed"])

    dele = sub.add_parser("delete", help="delete an ingested video from the library")
    dele.add_argument("key")

    imp = sub.add_parser("import-file", help="ingest a local SRT/VTT/JSON/TXT file")
    imp.add_argument("path")
    imp.add_argument("--title", default="")

    transcribe = sub.add_parser("transcribe", help="transcribe a local audio or video file")
    transcribe.add_argument("path")
    transcribe.add_argument("--title", default="")
    transcribe.add_argument("--language", default="auto", help="auto, zh, en, etc.")
    transcribe.add_argument("--url", default="", help="optional original page URL (e.g. Douyin/XHS) for traceability")
    transcribe.add_argument("--author", default="", help="optional author/creator name")
    transcribe.add_argument("--platform", default="", help="optional platform name (douyin/xiaohongshu/web)")
    transcribe.add_argument("--ingest-method", default="file", help="ingest method label (default: file)")
    transcribe.add_argument("--expected-duration", type=float, default=0.0, help="optional expected full video duration (seconds)")
    transcribe.add_argument("--clip-start", type=float, default=0.0, help="optional start offset (seconds) for partial clips")
    transcribe.add_argument("--force", action="store_true")

    videos = sub.add_parser("videos", help="list ingested videos")
    videos.add_argument("--collection", default=None)

    subs = sub.add_parser("subtitles", help="show grouped subtitles")
    subs.add_argument("key")
    subs.add_argument("--group", type=int, default=5)

    subs.add_argument("--start", type=float, default=0)
    subs.add_argument("--end", type=float)
    subs.add_argument("--compact", action="store_true")
    search = sub.add_parser("search", help="search transcripts")
    search.add_argument("query")
    search.add_argument("--mode", choices=["auto", "exact", "fuzzy"], default="auto")
    search.add_argument("--context", type=float, default=0)
    search.add_argument("--compact", action="store_true")
    search.add_argument("--key", default=None)
    search.add_argument("--limit", type=int, default=30)

    summary = sub.add_parser("summary", help="summarize one video")
    summary.add_argument("key")
    summary.add_argument("--level", default="balanced", choices=["brief", "balanced", "detailed"])
    summary.add_argument("--force", action="store_true")

    batch = sub.add_parser("batch", help="aggregate a collection")
    batch.add_argument("collection_id")
    batch.add_argument("--level", default="balanced")
    batch.add_argument("--force", action="store_true")

    ask = sub.add_parser("ask", help="ask a timestamp-grounded question")
    ask.add_argument("question")
    ask.add_argument("--key", default=None)

    export = sub.add_parser("export", help="export srt/txt/md")
    export.add_argument("key", nargs="?")
    export.add_argument("--collection")
    export.add_argument("--author")
    export.add_argument("--keys", nargs="+")
    export.add_argument("--fmt", default="md", choices=["srt", "txt", "md"])
    export.add_argument("--out", default=None)

    frame = sub.add_parser("capture-frame", help="capture a single video keyframe at seconds")
    frame.add_argument("path_or_key")
    frame.add_argument("seconds", type=float)
    frame.add_argument("--out", default=None)

    sub.add_parser("collections", help="list collections")
    bili_login = sub.add_parser("bili-login", help="sign in to Bilibili via official QR code (auto-saves cookies)")
    bili_login.add_argument("--timeout", type=int, default=180, help="max seconds to wait for scan (default: 180)")
    bili_login.add_argument("--qr-file", default=None, help="optional path to write QR code PNG")
    bili_login.add_argument("--generate-only", action="store_true",
                            help="generate QR code and print JSON immediately without blocking")
    bili_login.add_argument("--poll", default=None, metavar="QRCODE_KEY",
                            help="poll an existing qrcode_key (non-blocking or up to --timeout <= 30s)")
    sub.add_parser("mcp", help="run the stdio MCP server")
    return parser


def dispatch(args) -> None:
    if args.cmd == "serve":
        from .server import main as serve_main
        return serve_main()
    if args.cmd == "mcp":
        from .mcp_server import main as mcp_main
        return mcp_main()
    if args.cmd == "asr-profiles":
        report = profile_report(load_settings().asr_profile)
        if args.check_updates:
            report["upstream_updates"] = check_upstream_updates()
        out(report)
        return
    if args.cmd == "bili-login":
        import time
        from .bili_auth import poll_qr_login, start_qr_login

        settings = load_settings()
        if args.poll:
            res = poll_qr_login(settings, args.poll, wait_seconds=min(30, max(0, int(args.timeout))))
            out(res)
            return 0 if res.get("status") == "confirmed" else 1
        qr_path = Path(args.qr_file).expanduser().resolve() if args.qr_file else None
        started = start_qr_login(settings, qr_image_path=qr_path)
        if args.generate_only:
            out(started)
            return 0
        print(started["qr_ascii"], file=sys.stderr)
        print(f"QR image: {started['qr_image']}", file=sys.stderr)
        print("请用手机 B站 App 扫码并确认登录...", file=sys.stderr, flush=True)
        deadline = time.monotonic() + max(10, int(args.timeout))
        last_status = ""
        while True:
            remaining = int(max(0, deadline - time.monotonic()))
            res = poll_qr_login(settings, started["qrcode_key"], wait_seconds=min(4, remaining))
            if res["status"] == "confirmed":
                out(res)
                return 0
            if res["status"] == "expired":
                out(res)
                return 1
            if res["status"] != last_status:
                print(res["message"], file=sys.stderr, flush=True)
                last_status = res["status"]
            if time.monotonic() >= deadline:
                if not qr_path:
                    Path(started["qr_image"]).unlink(missing_ok=True)
                out({"status": "timeout", "authenticated": False, "message": "等待扫码超时，请重试 bili-login。"})
                return 1
    if args.cmd == "doctor":
        settings = load_settings()
        result = {"capabilities": settings.capabilities(), "warnings": settings.validate(),
                  "data_dir": str(settings.data_dir)}
        if args.settings:
            result["settings"] = _redacted(settings)
        if args.check or args.require_video:
            result.update(probe_environment(settings, online=args.online))
        if args.require_video:
            checks = result["checks"]
            missing = [name for name in ("ffmpeg", "yt_dlp") if not checks[name]["ok"]]
            if checks["asr_engine"].get("engine") in (None, "openai"):
                missing.append("local_asr")
            result["video_readiness"] = {"ok": not missing, "missing": missing}
            out(result)
            return int(bool(missing))
        out(result)
        return

    from .pipeline import VideoSeekService, result_status
    service = VideoSeekService()
    if args.cmd == "process":
        result = service.process_url(args.url, args.force, args.summarize, args.level)
        out(result)
        return 1 if result_status(result) == "FAILED" else 0
    elif args.cmd == "discover":
        out(service.discover(args.url, args.limit, args.since, args.min_duration, args.max_duration))
    elif args.cmd == "batch-import":
        result = service.process_batch(
            args.urls, collection_title=args.collection_title, force=args.force,
            subtitle_only=args.subtitle_only, summarize=args.summarize, level=args.level,
        )
        out(result)
        return 1 if result_status(result) == "FAILED" else 0
    elif args.cmd == "delete":
        out(service.delete_video(args.key))
    elif args.cmd == "import-file":
        out(service.import_file(args.path, args.title))
    elif args.cmd == "transcribe":
        out(service.import_media(
            args.path, args.title, args.language, args.force,
            source_url=args.url, author=args.author, platform=args.platform,
            ingest_method=args.ingest_method,
            expected_duration=args.expected_duration, clip_start=args.clip_start,
        ))
    elif args.cmd == "videos":
        out(service.videos(args.collection))
    elif args.cmd == "subtitles":
        out(service.subtitles(args.key, args.group, start_seconds=args.start, end_seconds=args.end, compact=args.compact))
    elif args.cmd == "search":
        out(service.search(args.query, args.key, args.limit, mode=args.mode, context_seconds=args.context, compact=args.compact))
    elif args.cmd == "summary":
        out(service.summarize(args.key, args.level, args.force))
    elif args.cmd == "batch":
        out(service.batch_summary(args.collection_id, args.level, args.force))
    elif args.cmd == "ask":
        out(service.ask(args.question, args.key))
    elif args.cmd == "export":
        text, _ = service.export(args.key, args.fmt, collection_id=args.collection, author=args.author, keys=args.keys)
        target = Path(args.out) if args.out else Path(f"export.{args.fmt}")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        out({"file": str(target.resolve()), "bytes": len(text.encode("utf-8"))})
    elif args.cmd == "capture-frame":
        out(service.capture_frame(args.path_or_key, args.seconds, args.out))
    elif args.cmd == "collections":
        out(service.collections())


def main() -> int:
    sys.stdout.reconfigure(errors="backslashreplace")
    if len(sys.argv) == 1:
        sys.argv.append("serve")  # `python -m vs_core` still starts the server directly
    args = build_parser().parse_args()
    try:
        return dispatch(args) or 0
    except VideoSeekError as exc:
        if args.cmd == "mcp":
            print(str(exc), file=sys.stderr)
            return 1
        out({"error": exc.as_dict()})
        return 1
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        if args.cmd == "mcp":
            print(str(exc), file=sys.stderr)
            return 1
        out({"error": {"code": "internal_error", "message": str(exc)}})
        return 1


if __name__ == "__main__":
    sys.exit(main())
