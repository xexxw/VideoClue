"""Typed error hierarchy. Every failure maps to a stable machine-readable code."""
from __future__ import annotations

from typing import Any


class VideoSeekError(Exception):
    code = "internal_error"
    status = 500

    def __init__(self, message: str, /, **context: Any) -> None:
        super().__init__(message)
        self.message = message
        self.context = context

    def as_dict(self) -> dict[str, Any]:
        detail = {**self.context, "code": self.code, "message": self.message}
        if self.code != "internal_error":
            detail.setdefault("retryable", self.code == "rate_limited")
            if self.code == "asr_error":
                detail.setdefault("stage", "asr")
        return detail


class ConfigError(VideoSeekError):
    code, status = "config_error", 500


class ValidationError(VideoSeekError):
    code, status = "validation_error", 400


class NotFound(VideoSeekError):
    code, status = "not_found", 404


class SourceError(VideoSeekError):
    code, status = "source_error", 502


class UnsupportedURL(SourceError):
    code, status = "unsupported_url", 400


class AuthRequired(SourceError):
    code, status = "auth_required", 401


class SubtitleNotFound(SourceError):
    code, status = "subtitle_not_found", 404


class RateLimited(SourceError):
    code, status = "rate_limited", 429


class ASRError(VideoSeekError):
    code, status = "asr_error", 502


class LLMError(VideoSeekError):
    code, status = "llm_error", 502
