"""Subtitle parsing, normalization, grouping, timestamp baking and export."""
from __future__ import annotations

import html
import json
import re
import urllib.parse
from typing import Iterable

from .errors import ValidationError
from .models import Group, Segment, format_time

_TAG_RE = re.compile(r"<[^>]+>")
_SRT_TIME = re.compile(
    r"(\d{1,3}):(\d{2}):(\d{2})[,.](\d{1,3})\s*-->\s*(\d{1,3}):(\d{2}):(\d{2})[,.](\d{1,3})"
)
_VTT_TIME = re.compile(
    r"(?:(\d{1,3}):)?(\d{2}):(\d{2})[.](\d{1,3})\s*-->\s*(?:(\d{1,3}):)?(\d{2}):(\d{2})[.](\d{1,3})"
)


def _clean(text: str) -> str:
    return html.unescape(_TAG_RE.sub("", text)).replace("\u00a0", " ").strip()


def _seconds(hms: tuple, frac: str) -> float:
    h, m, s = (int(x or 0) for x in hms)
    return h * 3600 + m * 60 + s + int(frac.ljust(3, "0")) / 1000


def parse_srt(text: str) -> list[Segment]:
    result: list[Segment] = []
    for block in re.split(r"\r?\n\s*\r?\n", text.lstrip("\ufeff")):
        lines = [ln for ln in block.splitlines() if ln.strip()]
        time_idx = next((i for i, ln in enumerate(lines) if _SRT_TIME.search(ln)), None)
        if time_idx is None:
            continue
        match = _SRT_TIME.search(lines[time_idx])
        assert match is not None
        g = match.groups()
        body = " ".join(lines[time_idx + 1 :]).strip()
        cleaned = _clean(body)
        if not cleaned:
            continue
        result.append(Segment(_seconds(g[0:3], g[3]), _seconds(g[4:7], g[7]), cleaned))
    return normalize(result)


def parse_vtt(text: str) -> list[Segment]:
    result: list[Segment] = []
    lines = text.lstrip("\ufeff").splitlines()
    i = 0
    while i < len(lines):
        line = lines[i].strip()
        match = _VTT_TIME.search(line)
        if not match:
            i += 1
            continue
        g = match.groups()
        body: list[str] = []
        i += 1
        while i < len(lines) and lines[i].strip():
            body.append(lines[i])
            i += 1
        cleaned = _clean(" ".join(body))
        if cleaned:
            result.append(
                Segment(
                    _seconds((g[0], g[1], g[2]), g[3]),
                    _seconds((g[4], g[5], g[6]), g[7]),
                    cleaned,
                )
            )
    return normalize(result)


def parse_bili_json(text: str) -> list[Segment]:
    """Bilibili subtitle JSON: {"body":[{"from":0.12,"to":3.08,"content":"..."}]}"""
    try:
        data = json.loads(text.lstrip("\ufeff"))
    except json.JSONDecodeError as exc:
        raise ValidationError("invalid subtitle JSON") from exc
    body = data.get("body") if isinstance(data, dict) else data
    if not isinstance(body, list):
        raise ValidationError("unexpected Bilibili subtitle format")
    result: list[Segment] = []
    for item in body:
        if not isinstance(item, dict):
            continue
        cleaned = _clean(str(item.get("content", "")))
        if not cleaned:
            continue
        try:
            start, end = float(item.get("from", 0)), float(item.get("to", 0))
        except (TypeError, ValueError):
            continue
        result.append(Segment(start, end, cleaned))
    return normalize(result)


def normalize(segments: Iterable[Segment]) -> list[Segment]:
    out: list[Segment] = []
    for seg in sorted(segments, key=lambda s: s.start):
        text = _clean(seg.text)
        if not text:
            continue
        start, end = float(seg.start), float(seg.end)
        if end <= start:
            end = start + 0.5
        if out and out[-1].text == text and start - out[-1].end < 0.3:
            out[-1].end = max(out[-1].end, end)
            continue
        out.append(Segment(round(start, 3), round(end, 3), text, seg.speaker))
    return out


def parse_auto(text: str, fmt: str = "auto") -> list[Segment]:
    """Detect format from content. fmt: auto|srt|vtt|bili_json."""
    if fmt != "auto":
        parsers = {"srt": parse_srt, "vtt": parse_vtt, "bili_json": parse_bili_json}
        if fmt not in parsers:
            raise ValidationError("unknown subtitle format", fmt=fmt)
        return parsers[fmt](text)
    stripped = text.lstrip("\ufeff").lstrip()
    if stripped.startswith("{"):
        return parse_bili_json(text)
    if stripped.upper().startswith("WEBVTT"):
        return parse_vtt(text)
    if _SRT_TIME.search(text):
        return parse_srt(text)
    if _VTT_TIME.search(text):
        return parse_vtt(text)
    raise ValidationError("cannot detect subtitle format")


def _join(texts: list[str]) -> str:
    merged = " ".join(texts)
    return re.sub(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])", "", merged)


def group(segments: list[Segment], size: int = 5) -> list[Group]:
    """Merge N cues into one display row, matching the screenshot's grouping slider."""
    if size < 1:
        raise ValidationError("group size must be >= 1", size=size)
    groups: list[Group] = []
    for i in range(0, len(segments), size):
        chunk = segments[i : i + size]
        groups.append(
            Group(chunk[0].start, chunk[-1].end, _join([s.text for s in chunk]), list(range(i, i + len(chunk))))
        )
    return groups


def bake(segments: list[Segment]) -> str:
    """Keep [MM:SS] inside every chunk so LLM answers can cite timestamps (YTRAG trick)."""
    return "\n".join(f"[{format_time(s.start)}] {s.text}" for s in segments)


def _chunk_dict(buf: list[tuple[Segment, str]]) -> dict:
    return {
        "start": buf[0][0].start,
        "end": max(buf[-1][0].end, buf[0][0].start),
        "text": "\n".join(line for _, line in buf),
    }


def chunk(segments: list[Segment], max_chars: int = 6000, overlap: int = 200) -> list[dict]:
    """Split a baked transcript into overlapping chunks for map-reduce summarization.

    Keep the real first/last cue times of each chunk (overlap lines belong to the
    previous chunk), otherwise the LLM cites timestamps that do not exist.
    """
    if max_chars < 500:
        raise ValidationError("max_chars too small", max_chars=max_chars)
    overlap = max(0, overlap)
    entries = [(seg, f"[{format_time(seg.start)}] {seg.text}") for seg in segments]
    chunks: list[dict] = []
    buf: list[tuple[Segment, str]] = []
    size = 0
    for seg, line in entries:
        if buf and size + len(line) > max_chars:
            chunks.append(_chunk_dict(buf))
            carry: list[tuple[Segment, str]] = []
            carry_size = 0
            for item in reversed(buf):
                if carry and carry_size + len(item[1]) > overlap:
                    break
                carry.insert(0, item)
                carry_size += len(item[1]) + 1
                if carry_size >= overlap:
                    break
            buf, size = carry, carry_size
        buf.append((seg, line))
        size += len(line) + 1
    if buf:
        chunks.append(_chunk_dict(buf))
    return chunks


def to_srt(segments: list[Segment]) -> str:
    def ts(value: float) -> str:
        ms = int(round(value * 1000))
        h, rem = divmod(ms, 3_600_000)
        m, rem = divmod(rem, 60_000)
        s, ms = divmod(rem, 1000)
        return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"

    return "\n\n".join(
        f"{i}\n{ts(s.start)} --> {ts(s.end)}\n{s.text}" for i, s in enumerate(segments, 1)
    ) + ("\n" if segments else "")


def to_txt(segments: list[Segment]) -> str:
    return "\n".join(s.text for s in segments)


def timestamp_url(video_url: str, seconds: float) -> str:
    """Build a direct seek URL for Bilibili / YouTube videos, or '' if unsupported."""
    url = (video_url or "").strip()
    if not url.startswith(("http://", "https://")):
        return ""
    sec = max(0, int(seconds))
    parsed = urllib.parse.urlsplit(url)
    host = (parsed.hostname or "").lower()
    if "bilibili.com" in host and "/video/" in parsed.path:
        qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=False)
        qs["t"] = [str(sec)]
        return urllib.parse.urlunsplit((
            parsed.scheme, parsed.netloc, parsed.path,
            urllib.parse.urlencode(qs, doseq=True), "",
        ))
    if "youtube.com" in host or host == "youtu.be":
        qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=False)
        qs["t"] = [f"{sec}s"]
        return urllib.parse.urlunsplit((
            parsed.scheme, parsed.netloc, parsed.path,
            urllib.parse.urlencode(qs, doseq=True), "",
        ))
    return ""


def to_md(video_title: str, segments: list[Segment], summary: str = "", video_url: str = "",
          *, section: bool = False) -> str:
    parts = [] if section else [f"# {video_title or 'Untitled'}", ""]
    if video_url and video_url.startswith(("http://", "https://")):
        parts += [f"> 来源：{video_url}", ""]
    if summary:
        parts += ["## 总结", "", summary, ""]
    parts += ["### 字幕" if section else "## 字幕", ""]
    for s in segments:
        label = format_time(s.start)
        jump = timestamp_url(video_url, s.start)
        ts_md = f"[**{label}**]({jump})" if jump else f"**{label}**"
        parts.append(f"- {ts_md} {s.text}")
    return "\n".join(parts) + "\n"
