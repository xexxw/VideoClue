"""URL -> adapter dispatch."""
from __future__ import annotations

from ..config import Settings
from ..errors import UnsupportedURL, ValidationError
from ..http import HttpClient
from .base import SourceAdapter
from .bilibili import BilibiliAdapter
from .youtube import YouTubeAdapter


def resolve(url: str, settings: Settings, client: HttpClient) -> SourceAdapter:
    candidate = (url or "").strip()
    if not candidate:
        raise ValidationError("url is required")
    low = candidate.lower()
    if "bilibili.com" in low or "b23.tv" in low:
        return BilibiliAdapter(settings, client)
    if "youtube.com" in low or "youtu.be" in low:
        return YouTubeAdapter(settings, client)
    raise UnsupportedURL("only bilibili.com, b23.tv, youtube.com and youtu.be are supported", url=candidate[:200])
