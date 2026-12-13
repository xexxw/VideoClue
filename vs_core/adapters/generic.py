"""Generic fallback adapter powered by yt-dlp for Douyin, Kuaishou, podcasts and other sites."""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from ..errors import SourceError, SubtitleNotFound
from ..models import Segment, VideoRef
from ..subtitles import parse_auto
from .base import ParsedSource, SourceAdapter
from .share import mobile_link, redact_error_detail
from .media import download_audio, fetch_subtitle_files, ytdlp


def _fmt_date(raw: object) -> str:
    text = str(raw or "").strip()
    if len(text) == 8 and text.isdigit():
        return f"{text[:4]}-{text[4:6]}-{text[6:8]}"
    return ""


def _slug(raw: object, fallback: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]", "_", str(raw or "").strip()).strip("_")
    return cleaned[:64] or fallback


class GenericAdapter(SourceAdapter):
    name = "generic"

    def _cookie_args(self) -> list[str]:
        if self.settings.yt_cookies_file:
            cookie_path = Path(self.settings.yt_cookies_file).expanduser()
            if cookie_path.is_file():
                return ["--cookies", str(cookie_path)]
        return []

    def parse(self, url: str) -> ParsedSource:
        url = mobile_link(url, self.settings.http_timeout)
        args = ["--skip-download", "--dump-json", "--no-playlist", *self._cookie_args()]
        try:
            out = ytdlp(self.settings, [*args, "--", url], timeout=180)
        except SourceError as exc:
            if exc.message == "yt-dlp failed" and url.startswith(("https://www.douyin.com/video/", "https://www.xiaohongshu.com/explore/")):
                plat = "douyin" if "douyin.com" in url else "xiaohongshu"
                detail = redact_error_detail(str(exc.context.get("detail") or ""))
                raise SourceError(
                    "视频解析失败，请确认是可播放的视频并保留完整分享参数。"
                    "可使用浏览器扩展导入，或配置 VS_YT_COOKIES_FILE / 导入本地文件。",
                    platform=plat,
                    stage="resolve",
                    retryable=False,
                    next_action="browser_import",
                    detail=detail,
                ) from exc
            raise
        lines = [ln for ln in out.strip().splitlines() if ln.strip().startswith("{")]
        if not lines:
            raise SourceError("yt-dlp returned no metadata for link", url=url[:200])
        try:
            meta = json.loads(lines[-1])
        except json.JSONDecodeError as exc:
            raise SourceError("invalid yt-dlp metadata JSON", url=url[:200]) from exc
        return ParsedSource([self._to_ref(meta, url)])

    def discover(self, url: str, limit: int = 30) -> ParsedSource:
        url = mobile_link(url, self.settings.http_timeout)
        if url.startswith(("https://www.douyin.com/video/", "https://www.xiaohongshu.com/explore/")):
            return self.parse(url)
        cap = max(1, min(int(limit), 100))
        out = ytdlp(
            self.settings,
            ["--flat-playlist", "--dump-json", "--playlist-end", str(cap), *self._cookie_args(), "--", url],
            timeout=300,
        )
        videos: list[VideoRef] = []
        title = ""
        for idx, line in enumerate(out.strip().splitlines(), 1):
            if not line.strip().startswith("{"):
                continue
            try:
                meta = json.loads(line)
            except json.JSONDecodeError:
                continue
            item_url = str(meta.get("webpage_url") or meta.get("url") or url)
            if not item_url.startswith(("http://", "https://")):
                item_url = url
            ref = self._to_ref(meta, item_url, page=idx)
            if not title:
                title = str(meta.get("playlist_title") or meta.get("channel") or meta.get("uploader") or "")
            videos.append(ref)
        if not videos:
            return super().discover(url, cap)
        cid = f"generic-{hashlib.sha256(url.encode('utf-8')).hexdigest()[:10]}" if len(videos) > 1 else None
        return ParsedSource(videos=videos, collection_id=cid, collection_title=title, total=len(videos))

    @staticmethod
    def _to_ref(meta: dict, fallback_url: str, page: int = 1) -> VideoRef:
        platform = _slug(meta.get("extractor_key") or meta.get("extractor") or "web", "web").lower()
        fallback_id = hashlib.sha256(fallback_url.encode("utf-8")).hexdigest()[:16]
        vid = _slug(meta.get("id"), fallback_id)
        target_url = str(meta.get("webpage_url") or fallback_url)
        return VideoRef(
            platform=platform,
            video_id=vid,
            url=target_url,
            title=str(meta.get("title") or vid),
            duration=float(meta.get("duration") or 0),
            page=page,
            author=str(meta.get("channel") or meta.get("uploader") or meta.get("creator") or ""),
            published_at=_fmt_date(meta.get("upload_date")),
            description=str(meta.get("description") or "")[:500],
        )

    def fetch_subtitle(self, video: VideoRef) -> tuple[list[Segment], str]:
        workdir = self.settings.data_dir / "cache" / "subs" / _slug(video.key, "generic")
        files: list[Path] = []
        last_error: Exception | None = None
        for langs in ("zh.*,en.*", "all"):
            try:
                files = fetch_subtitle_files(self.settings, video.url, workdir, langs)
            except SourceError as exc:
                last_error = exc
                continue
            if files:
                break
        if not files:
            raise SubtitleNotFound("no platform captions via yt-dlp; falling back to ASR",
                                   key=video.key, detail=str(last_error)[:160])
        files.sort(key=lambda p: (0 if re.search(r"\.zh", p.name, re.I) else 1, p.name))
        try:
            segments = parse_auto(files[0].read_text(encoding="utf-8", errors="replace"))
        except (OSError, ValueError) as exc:
            raise SubtitleNotFound("caption file could not be parsed", key=video.key) from exc
        if not segments:
            raise SubtitleNotFound("caption file is empty", key=video.key)
        return segments, "auto"

    def fetch_audio(self, video: VideoRef, dest: Path) -> Path:
        return download_audio(self.settings, video.url, dest)
