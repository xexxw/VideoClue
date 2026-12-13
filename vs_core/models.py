"""Domain objects shared across adapters, storage, LLM and API layers."""
from __future__ import annotations

from dataclasses import dataclass, field, asdict


@dataclass
class Segment:
    start: float
    end: float
    text: str
    speaker: str | None = None

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class VideoRef:
    platform: str
    video_id: str
    url: str
    title: str = ""
    duration: float = 0.0
    cid: str | None = None
    collection_id: str | None = None
    collection_title: str | None = None
    page: int = 1
    author: str = ""
    published_at: str = ""
    description: str = ""
    local_path: str = ""
    ingest_method: str = ""
    extra: dict = field(default_factory=dict)

    @property
    def key(self) -> str:
        return f"{self.platform}:{self.video_id}"

    def to_dict(self) -> dict:
        return asdict(self) | {"key": self.key}


@dataclass
class Group:
    """A display row in the subtitle panel (screenshot: 'subtitle grouping = 5')."""
    start: float
    end: float
    text: str
    indices: list[int]

    @property
    def label(self) -> str:
        return f"{format_time(self.start)} - {format_time(self.end)}"

    def to_dict(self) -> dict:
        return {
            "start": self.start,
            "end": self.end,
            "text": self.text,
            "indices": self.indices,
            "label": self.label,
        }


def format_time(seconds: float) -> str:
    total = max(0, int(seconds))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"
