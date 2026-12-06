"""Adapter contract shared by all platforms."""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path

from ..config import Settings
from ..http import HttpClient
from ..models import Segment, VideoRef


@dataclass
class ParsedSource:
    videos: list[VideoRef] = field(default_factory=list)
    collection_id: str | None = None
    collection_title: str = ""
    total: int = 0
    selected: VideoRef | None = None

    @property
    def is_collection(self) -> bool:
        return self.collection_id is not None


class SourceAdapter(ABC):
    name = "base"

    def __init__(self, settings: Settings, client: HttpClient) -> None:
        self.settings = settings
        self.client = client

    @abstractmethod
    def parse(self, url: str) -> ParsedSource:
        """Resolve a single link, a playlist/collection link, or a multi-part video."""

    def discover(self, url: str, limit: int = 30) -> ParsedSource:
        """Fetch lightweight candidate video metadata without downloading media."""
        parsed = self.parse(url)
        cap = max(1, min(int(limit), 100))
        return ParsedSource(
            videos=parsed.videos[:cap],
            collection_id=parsed.collection_id,
            collection_title=parsed.collection_title,
            total=parsed.total or len(parsed.videos),
        )

    @abstractmethod
    def fetch_subtitle(self, video: VideoRef) -> tuple[list[Segment], str]:
        """Return (segments, language). Raise SubtitleNotFound when unavailable."""

    @abstractmethod
    def fetch_audio(self, video: VideoRef, dest: Path) -> Path:
        """Download/normalize audio to 16kHz mono WAV for ASR."""
