"""YouTube adapter via the yt-dlp CLI (captions, playlists, audio)."""
from __future__ import annotations

import json
import re
import urllib.parse
from pathlib import Path

from ..errors import SourceError, SubtitleNotFound, UnsupportedURL
from ..models import Segment, VideoRef
from ..subtitles import parse_auto
from .base import ParsedSource, SourceAdapter
from .media import download_audio, fetch_subtitle_files, ytdlp

_VIDEO_ID = re.compile(r"(?:v=|youtu\.be/|/shorts/|/embed/|/live/)([A-Za-z0-9_-]{11})")
_PLAYLIST_ID = re.compile(r"[?&]list=([A-Za-z0-9_-]+)")


class YouTubeAdapter(SourceAdapter):
    name = "youtube"

    def parse(self, url: str) -> ParsedSource:
        video_match = _VIDEO_ID.search(url)
        playlist_match = _PLAYLIST_ID.search(url)
        is_playlist = bool(playlist_match) and (not video_match or "/playlist" in url)
        if is_playlist:
            return self._playlist(url, playlist_match.group(1))
        if not video_match:
            raise UnsupportedURL("not a YouTube video link", url=url)

        title, duration = "", 0.0
        try:
            out = ytdlp(self.settings, ["--skip-download", "--dump-json", "--no-playlist", url])
            meta = json.loads(out.strip().splitlines()[-1])
            title = meta.get("title", "")
            duration = float(meta.get("duration") or 0)
        except (SourceError, ValueError, IndexError, TypeError):
            pass  # metadata is optional; subtitles can still be fetched later
        video_id = video_match.group(1)
        return ParsedSource([
            VideoRef(
                platform="youtube", video_id=video_id,
                url=f"https://www.youtube.com/watch?v={video_id}",
                title=title or f"YouTube {video_id}", duration=duration,
            )
        ])

    def _playlist(self, url: str, list_id: str) -> ParsedSource:
        out = ytdlp(self.settings, ["--flat-playlist", "--dump-json", url], timeout=300)
        videos: list[VideoRef] = []
        for number, line in enumerate(out.strip().splitlines(), 1):
            if not line.strip().startswith("{"):
                continue
            try:
                meta = json.loads(line)
            except json.JSONDecodeError:
                continue
            vid = meta.get("id") or ""
            if not vid:
                continue
            videos.append(VideoRef(
                platform="youtube", video_id=vid,
                url=f"https://www.youtube.com/watch?v={vid}",
                title=meta.get("title", "") or vid, duration=float(meta.get("duration") or 0),
                page=number, collection_id=f"yt-list-{list_id}",
                collection_title=urllib.parse.unquote(list_id), extra={"playlist_id": list_id},
            ))
        if not videos:
            raise SourceError("playlist is empty or yt-dlp could not read it", playlist=list_id)
        return ParsedSource(
            videos, collection_id=f"yt-list-{list_id}",
            collection_title=urllib.parse.unquote(list_id), total=len(videos),
        )

    def fetch_subtitle(self, video: VideoRef) -> tuple[list[Segment], str]:
        workdir = self.settings.data_dir / "cache" / "subs" / video.video_id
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
            raise SubtitleNotFound(
                "no captions available (or yt-dlp was blocked by PO Token / SABR); "
                "update yt-dlp and provide VS_YT_COOKIES_FILE if needed",
                key=video.key, detail=str(last_error),
            )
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
