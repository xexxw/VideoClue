"""URL -> adapter dispatch."""
from __future__ import annotations

import urllib.parse

from ..config import Settings
from ..errors import UnsupportedURL, ValidationError
from ..http import HttpClient
from .base import SourceAdapter
from .bilibili import BilibiliAdapter
from .generic import GenericAdapter
from .youtube import YouTubeAdapter


def resolve(url: str, settings: Settings, client: HttpClient) -> SourceAdapter:
    candidate = (url or "").strip()
    if not candidate:
        raise ValidationError("url is required")
    low = candidate.lower()
    if "bilibili.com" in low or "b23.tv" in low or low.startswith("bili:uid:"):
        return BilibiliAdapter(settings, client)
    if "youtube.com" in low or "youtu.be" in low:
        return YouTubeAdapter(settings, client)
    parsed = urllib.parse.urlsplit(candidate)
    if parsed.scheme in ("http", "https") and parsed.netloc:
        return GenericAdapter(settings, client)
    raise UnsupportedURL("URL must be a valid http(s) link or bili:uid:<mid>", url=candidate[:200])
