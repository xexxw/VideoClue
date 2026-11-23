"""Platform adapters for link resolution, subtitles and audio."""
from .base import ParsedSource, SourceAdapter
from .router import resolve

__all__ = ["ParsedSource", "SourceAdapter", "resolve"]
