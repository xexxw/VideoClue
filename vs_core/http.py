"""Small stdlib-only HTTP client with retry, typed errors and safe defaults."""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from .config import Settings
from .errors import RateLimited, SourceError


class HttpClient:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def _headers(self, extra: dict | None = None) -> dict:
        headers = {
            "User-Agent": self.settings.user_agent,
            "Accept": "application/json, text/plain, */*",
            "Accept-Encoding": "identity",
        }
        if extra:
            headers.update(extra)
        return headers

    def request(
        self,
        url: str,
        params: dict | None = None,
        headers: dict | None = None,
        timeout: int | None = None,
        retries: int = 2,
    ) -> bytes:
        full = url + (("&" if "?" in url else "?") + urllib.parse.urlencode(params) if params else "")
        last_error: Exception | None = None
        for attempt in range(retries + 1):
            req = urllib.request.Request(full, headers=self._headers(headers))
            try:
                with urllib.request.urlopen(req, timeout=timeout or self.settings.http_timeout) as resp:
                    return resp.read()
            except urllib.error.HTTPError as exc:
                if exc.code == 429:
                    raise RateLimited("upstream rate limited", url=url) from exc
                last_error = exc
                if exc.code in (403, 412):
                    break  # anti-bot / risk control: retrying will not help
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_error = exc
            if attempt < retries:
                time.sleep(0.4 * (attempt + 1))
        retryable = not isinstance(last_error, urllib.error.HTTPError) or last_error.code >= 500
        raise SourceError("upstream request failed", url=url, detail=str(last_error),
                          stage="request", retryable=retryable)

    def get_json(self, url: str, params: dict | None = None, headers: dict | None = None) -> Any:
        raw = self.request(url, params=params, headers=headers)
        try:
            return json.loads(raw.decode("utf-8", "replace"))
        except json.JSONDecodeError as exc:
            raise SourceError("upstream returned invalid JSON", url=url) from exc

    def get_text(self, url: str, params: dict | None = None, headers: dict | None = None) -> str:
        return self.request(url, params=params, headers=headers).decode("utf-8", "replace")
