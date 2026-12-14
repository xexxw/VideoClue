"""Orchestration: subtitle-first -> ASR fallback -> persist -> summarize -> batch/QA."""
from __future__ import annotations

import hashlib
import json
import math
import wave
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Callable

from .adapters.media import capture_frame as _capture_frame, normalize_audio
from .adapters.base import ParsedSource, SourceAdapter
from .adapters.router import resolve
from .adapters.share import canonical_identity, extract_link
from .asr import ASREngine, select_engine
from .asr_profiles import timing_for_engine
from .config import Settings, load_settings
from .errors import ASRError, LLMError, NotFound, RateLimited, ValidationError, VideoSeekError
from .http import HttpClient
from .llm import BRIDGE_JOB_ID, LLMClient
from .models import Segment, VideoRef
from .store import INCOMPLETE_QUALITIES, Store
from . import subtitles as sub

ProgressFn = Callable[[dict], None]
MEDIA_SUFFIXES = frozenset({
    ".aac", ".aif", ".aiff", ".caf", ".flac", ".m4a", ".m4v", ".mkv", ".mov",
    ".mp3", ".mp4", ".ogg", ".opus", ".wav", ".webm", ".wma", ".wmv",
})
_ASR_LOCK = threading.RLock()
_BILI_BVID_RE = re.compile(r"(BV[0-9A-Za-z]{10})", re.I)
_BILI_PART_RE = re.compile(r"[?&]p=(\d+)")


class _JobCancelled(Exception):
    """Internal cooperative cancellation signal for background jobs."""


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _probe_media_duration(ffmpeg_bin: str, path: Path) -> float | None:
    """Best-effort media duration probe for WAV (stdlib) and MP4/WebM/M4A (ffprobe)."""
    if path.suffix.lower() == ".wav":
        try:
            with wave.open(str(path), "rb") as probe:
                if probe.getframerate() > 0:
                    return probe.getnframes() / probe.getframerate()
        except (OSError, EOFError, wave.Error):
            return None
    ffprobe = ""
    if ffmpeg_bin:
        cand = Path(ffmpeg_bin).with_name("ffprobe.exe" if os.name == "nt" else "ffprobe")
        if cand.is_file():
            ffprobe = str(cand)
    ffprobe = ffprobe or shutil.which("ffprobe") or ""
    if not ffprobe:
        return None
    try:
        proc = subprocess.run(
            [ffprobe, "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
            capture_output=True, text=True, timeout=10, check=False,
        )
        if proc.returncode == 0:
            val = float((proc.stdout or "").strip())
            if math.isfinite(val) and val > 0:
                return val
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return None


def result_status(result: dict) -> str:
    if result.get("cancelled"):
        return "CANCELLED"
    if not result.get("errors"):
        return "READY"
    return "PARTIAL" if result.get("processed") or result.get("skipped") else "FAILED"


def _seconds(value, name: str) -> float:
    try:
        seconds = float(value)
    except (TypeError, ValueError, OverflowError):
        raise ValidationError(f"{name} must be a non-negative number") from None
    if not math.isfinite(seconds) or seconds < 0:
        raise ValidationError(f"invalid {name}")
    return seconds


def _quality(video: dict) -> dict:
    return {field: video[field] for field in ("quality", "coverage", "audio_duration", "transcript_end")}


def _select_video_for_url(parsed: ParsedSource, url: str) -> VideoRef:
    """Pick the video matching `url` when an adapter returns a full collection/season."""
    selected = getattr(parsed, "selected", None)
    if selected is not None:
        return selected
    videos = parsed.videos
    if len(videos) <= 1:
        return videos[0]
    bvid_match = _BILI_BVID_RE.search(url)
    part_match = _BILI_PART_RE.search(url)
    target_part = int(part_match.group(1)) if part_match else None
    if bvid_match:
        target = bvid_match.group(1).lower()
        exact_key = f"{target}_p{target_part}" if target_part else None
        for video in videos:
            vid_low = video.video_id.lower()
            extra_bvid = str(video.extra.get("bvid") or "").lower()
            if exact_key and vid_low == exact_key:
                return video
            if extra_bvid == target or vid_low == target or vid_low.split("_p", 1)[0] == target:
                if target_part is None or video.page == target_part:
                    return video
        raise ValidationError("requested video not found in parsed collection", url=url[:200])
    clean_url = url.strip().rstrip("/")
    for video in videos:
        if video.url.strip().rstrip("/") == clean_url:
            return video
    return videos[0]


def _pid_alive(pid: int) -> bool:
    """Return True if a process with `pid` is currently alive on this host."""
    if pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if sys.platform == "win32":
        try:
            import ctypes
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
            if not handle:
                return False
            try:
                code = ctypes.c_ulong()
                if kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                    return code.value == 259  # STILL_ACTIVE
                return False
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _read_text(file: Path) -> str:
    """Subtitle files in the wild are often UTF-8 BOM, plain UTF-8 or GB18030."""
    raw = file.read_bytes()
    for encoding in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


class VideoSeekService:
    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or load_settings()
        self.client = HttpClient(self.settings)
        self.store = Store(self.settings.db_path)
        self.llm = LLMClient(self.settings)
        self._listeners: list[ProgressFn] = []
        self._job_lock = threading.Lock()
        self._job_results: dict[str, dict] = {}
        self._job_cancels: dict[str, threading.Event] = {}
        self._job_slots = threading.BoundedSemaphore(4)

    def on_progress(self, fn: ProgressFn) -> None:
        self._listeners.append(fn)

    def _notify_listeners(
        self, job_id: str, key: str, stage: str, status: str, message: str = "",
        progress: dict | None = None,
    ) -> None:
        event = {"job_id": job_id, "key": key, "stage": stage, "status": status, "message": message}
        if progress is not None:
            event["progress"] = progress
        for fn in list(self._listeners):
            try:
                fn(event)
            except Exception:
                pass  # a broken SSE client must not break processing

    def _emit(
        self, job_id: str, key: str, stage: str, status: str, message: str = "",
        progress: dict | None = None,
    ) -> None:
        self.store.set_job(job_id, key, stage, status, message, progress=progress)
        self._notify_listeners(job_id, key, stage, status, message, progress)

    # ---- async jobs ---------------------------------------------------------
    def process_url_async(
        self, url: str, force: bool = False, summarize: bool = False, level: str = "balanced"
    ) -> str:
        return self.start_job(url, lambda: self.process_url(url, force, summarize, level))

    def start_job(self, label: str, run: Callable[[], dict]) -> str:
        """Return immediately so the same MCP client can poll or answer the LLM bridge."""
        if not self._job_slots.acquire(blocking=False):
            raise RateLimited("all background job slots are occupied; poll active jobs before retrying")
        job_id = uuid.uuid4().hex[:12]
        label = label[:200]

        def runner() -> None:
            token = BRIDGE_JOB_ID.set(job_id)
            try:
                self._check_cancelled()
                result = run()
                status = result_status(result)
                error = result["errors"][0] if status == "FAILED" else None
                entry = {"status": status, "result": result, "error": error}
            except _JobCancelled:
                entry = {"status": "CANCELLED", "result": {"cancelled": True}, "error": None}
            except VideoSeekError as exc:
                entry = {"status": "FAILED", "result": None, "error": exc.as_dict()}
            except Exception as exc:
                entry = {"status": "FAILED", "result": None,
                         "error": {"code": "unexpected", "message": str(exc)[:300]}}
            finally:
                BRIDGE_JOB_ID.reset(token)
            try:
                result = entry["result"] or {}
                message = (entry["error"] or {}).get("message", "")
                if "processed" in result:
                    message = f"{len(result['processed'])} processed, {len(result.get('errors', []))} failed"
                # Persist terminal status to SQLite and publish in-memory atomically under _job_lock,
                # so callers never observe PROCESSING after SQLite DONE nor unlink the DB while set_job runs.
                with self._job_lock:
                    try:
                        self.store.set_job(job_id, label, "DONE", entry["status"], message, progress=entry)
                    finally:
                        self._job_results[job_id] = entry
                        self._job_cancels.pop(job_id, None)
                self._notify_listeners(job_id, label, "DONE", entry["status"], message, entry)
            finally:
                with self._job_lock:
                    if self._job_results.get(job_id, {}).get("status") == "PROCESSING":
                        self._job_results[job_id] = entry
                    self._job_cancels.pop(job_id, None)
                self._job_slots.release()

        try:
            with self._job_lock:
                completed = [key for key, entry in self._job_results.items()
                             if entry["status"] != "PROCESSING"]
                for key in completed[:-63]:
                    del self._job_results[key]
                self._job_results[job_id] = {"status": "PROCESSING", "result": None, "error": None}
                self._job_cancels[job_id] = threading.Event()
            self._emit(job_id, label, "REQUEST", "PROCESSING", "queued")
            threading.Thread(target=runner, name=f"vs-job-{job_id}", daemon=True).start()
        except Exception:
            with self._job_lock:
                self._job_results.pop(job_id, None)
                self._job_cancels.pop(job_id, None)
            self._job_slots.release()
            raise
        return job_id

    def is_cancelled(self, job_id: str | None) -> bool:
        if not job_id:
            return False
        with self._job_lock:
            ev = self._job_cancels.get(job_id)
        return bool(ev and ev.is_set())

    def _check_cancelled(self) -> None:
        if self.is_cancelled(BRIDGE_JOB_ID.get()):
            raise _JobCancelled()

    def cancel_job(self, job_id: str) -> dict:
        """Request cooperative cancellation of an active background job."""
        job_id = (job_id or "").strip()
        if not job_id:
            raise ValidationError("job_id is required")
        with self._job_lock:
            ev = self._job_cancels.get(job_id)
            entry = self._job_results.get(job_id)
        if ev is not None:
            ev.set()
            return {"job_id": job_id, "cancelling": True, "status": "PROCESSING"}
        if entry is not None:
            return {"job_id": job_id, "cancelling": False, "status": entry["status"]}
        persisted = self.store.get_job_or_none(job_id)
        if persisted:
            return {"job_id": job_id, "cancelling": False, "status": persisted["status"]}
        raise NotFound("job not found", id=job_id)

    def get_job_result(self, job_id: str) -> dict | None:
        """Return {'status','result','error'} for an async job, falling back to SQLite after restart."""
        with self._job_lock:
            entry = self._job_results.get(job_id)
            if entry is not None:
                res = dict(entry)
                if res["status"] == "PROCESSING":
                    persisted = self.store.get_job_or_none(job_id)
                    if persisted and isinstance(persisted.get("progress"), dict):
                        res["progress"] = persisted["progress"]
                return res
        persisted = self.store.get_job_or_none(job_id)
        if not persisted:
            return None
        prog = persisted.get("progress")
        if isinstance(prog, dict) and {"status", "result", "error"} <= prog.keys():
            return {**prog, "persisted": True}
        if persisted["status"] == "PROCESSING":
            owner_pid = int(persisted.get("owner_pid") or 0)
            if owner_pid > 0 and owner_pid != os.getpid() and _pid_alive(owner_pid):
                res: dict = {
                    "status": "PROCESSING",
                    "result": None,
                    "error": None,
                    "owner_pid": owner_pid,
                    "persisted": True,
                }
                if isinstance(prog, dict):
                    res["progress"] = prog
                return res
            err = {"code": "interrupted", "message": persisted.get("message") or "job interrupted by restart"}
            return {"status": "FAILED", "result": None, "error": err, "persisted": True}
        return {
            "status": persisted["status"],
            "result": None,
            "error": None,
            "persisted": True,
        }

    # ---- discovery & batch ingestion ----------------------------------------
    def discover(
        self,
        url: str,
        limit: int = 30,
        since: str | None = None,
        min_duration: float | None = None,
        max_duration: float | None = None,
    ) -> dict:
        """Fetch lightweight candidate video metadata (UP space / channel / playlist) for Agent filtering."""
        url = extract_link(url)
        adapter = resolve(url, self.settings, self.client)
        cap = max(1, min(int(limit), 100))
        parsed = adapter.discover(url, limit=cap)
        since_norm = (since or "").strip()
        if since_norm and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", since_norm):
            raise ValidationError("since must be formatted as YYYY-MM-DD", since=since_norm)

        filtered: list[VideoRef] = []
        for video in parsed.videos:
            if since_norm and video.published_at and video.published_at < since_norm:
                continue
            if min_duration is not None and video.duration and video.duration < float(min_duration):
                continue
            if max_duration is not None and video.duration and video.duration > float(max_duration):
                continue
            filtered.append(video)

        ingested = self.store.existing_keys([v.key for v in filtered])
        items = [
            {
                "key": v.key,
                "url": v.url,
                "title": v.title,
                "author": v.author,
                "duration": v.duration,
                "duration_label": sub.format_time(v.duration) if v.duration else "",
                "published_at": v.published_at,
                "description": v.description[:240],
                "already_ingested": v.key in ingested,
                **({"is_charging": bool(v.extra["is_charging"])} if "is_charging" in v.extra else {}),
            }
            for v in filtered
        ]
        total_dur = sum(v.duration for v in filtered if v.key not in ingested)
        return {
            "source_url": url,
            "platform": adapter.name,
            "collection_id": parsed.collection_id,
            "collection_title": parsed.collection_title,
            "total_discovered": parsed.total or len(parsed.videos),
            "returned": len(items),
            "already_ingested_count": sum(1 for item in items if item["already_ingested"]),
            "estimated_new_duration_seconds": round(total_dur, 1),
            "videos": items,
        }

    def process_batch_async(
        self,
        urls: list[str],
        collection_title: str = "",
        force: bool = False,
        subtitle_only: bool = False,
        summarize: bool = False,
        level: str = "balanced",
    ) -> str:
        clean = [str(u).strip() for u in (urls or []) if str(u).strip()]
        if not clean:
            raise ValidationError("urls must be a non-empty list")
        if len(clean) > 100:
            raise ValidationError("urls exceeds maximum batch size of 100", count=len(clean))
        label = collection_title or f"batch:{len(clean)} videos"
        return self.start_job(
            label,
            lambda: self.process_batch(
                clean, collection_title=collection_title, force=force,
                subtitle_only=subtitle_only, summarize=summarize, level=level,
                job_id=BRIDGE_JOB_ID.get(),
            ),
        )

    def process_batch(
        self,
        urls: list[str],
        collection_title: str = "",
        force: bool = False,
        subtitle_only: bool = False,
        summarize: bool = False,
        level: str = "balanced",
        job_id: str | None = None,
    ) -> dict:
        """Process a filtered list of video URLs sequentially and optionally group into a collection."""
        raw_urls = [str(u).strip() for u in (urls or []) if str(u).strip()]
        if not raw_urls:
            raise ValidationError("urls must be a non-empty list")
        if len(raw_urls) > 100:
            raise ValidationError("urls exceeds maximum batch size of 100", count=len(raw_urls))

        cleaned_urls: list[str] = []
        pre_errors: list[dict] = []
        for raw in raw_urls:
            try:
                cleaned_urls.append(extract_link(raw))
            except VideoSeekError as exc:
                pre_errors.append({"url": raw[:200], "stage": "resolve", **exc.as_dict()})
        unique_urls = list(dict.fromkeys(cleaned_urls))
        if not unique_urls:
            return {
                "collection_id": None, "collection_title": collection_title.strip()[:120],
                "requested": len(raw_urls), "subtitle_only": subtitle_only, "cancelled": False,
                "processed": [], "skipped": [], "errors": pre_errors,
            }

        collection_id: str | None = None
        if collection_title.strip():
            title = collection_title.strip()[:120]
            digest = hashlib.sha256(title.encode("utf-8")).hexdigest()[:10]
            collection_id = f"batch-{digest}"
            self.store.register_collection(collection_id, "batch", title, unique_urls[0], len(unique_urls))
        else:
            title = ""

        processed: list[dict] = []
        skipped: list[dict] = []
        errors: list[dict] = list(pre_errors)
        total = len(unique_urls) + len(pre_errors)

        def report(idx: int, current_label: str) -> None:
            if not job_id:
                return
            self._emit(
                job_id, title or "batch", "BATCH", "PROCESSING",
                f"{idx}/{total}: {current_label}"[:200],
                progress={
                    "total": total, "completed": idx,
                    "processed": len(processed), "skipped": len(skipped),
                    "errors": len(errors), "current": current_label[:120],
                },
            )

        known = {} if force else self.store.ingested_urls(unique_urls)
        cancelled = False
        for idx, url in enumerate(unique_urls, 1):
            if self.is_cancelled(job_id):
                cancelled = True
                break
            report(idx - 1, url)
            try:
                video = known.get(url)
                if video is None:
                    url = extract_link(url)
                    adapter = resolve(url, self.settings, self.client)
                    parsed = adapter.parse(url)
                    if not parsed.videos:
                        raise VideoSeekError("no videos resolved from link", url=url[:200])
                    video = _select_video_for_url(parsed, url)
                if collection_id:
                    video.collection_id = collection_id
                    video.collection_title = title
                    video.page = idx
            except VideoSeekError as exc:
                errors.append({"url": url, "stage": "resolve", **exc.as_dict()})
                continue
            except Exception as exc:
                errors.append({"url": url, "code": "unexpected", "message": str(exc)[:300]})
                continue

            if url in known or (not force and self.store.has_complete_transcript(video.key)):
                if collection_id:
                    self.store.upsert_video(video)
                    self.store.new_items(collection_id, [video.key])
                skipped.append({"key": video.key, "url": url, "title": video.title, "reason": "already ingested"})
                continue

            try:
                item = self._process_one(adapter, video, summarize, level, subtitle_only=subtitle_only, force=force)
                if collection_id:
                    self.store.new_items(collection_id, [video.key])
                processed.append(item)
            except _JobCancelled:
                cancelled = True
                break
            except VideoSeekError as exc:
                if subtitle_only and exc.code in {"subtitle_not_found", "auth_required", "asr_error"}:
                    skipped.append({"key": video.key, "url": url, "title": video.title,
                                    "reason": f"subtitle_only: {exc.message}"})
                else:
                    errors.append({"key": video.key, "url": url, "title": video.title, **exc.as_dict()})
            except Exception as exc:
                errors.append({"key": video.key, "url": url, "title": video.title,
                               "code": "unexpected", "message": str(exc)[:300]})

        report(len(processed) + len(skipped) + len(errors), "cancelled" if cancelled else "finished")
        return {
            "collection_id": collection_id,
            "collection_title": title,
            "requested": total,
            "subtitle_only": subtitle_only,
            "cancelled": cancelled,
            "processed": processed,
            "skipped": skipped,
            "errors": errors,
        }

    # ---- ingestion ----------------------------------------------------------
    def process_url(
        self, url: str, force: bool = False, summarize: bool = False, level: str = "balanced"
    ) -> dict:
        try:
            url = extract_link(url)
            adapter = resolve(url, self.settings, self.client)
            parsed = adapter.parse(url)
        except VideoSeekError as exc:
            exc.context.setdefault("stage", "resolve")
            raise
        videos = parsed.videos
        if not videos:
            raise VideoSeekError("no videos resolved from link", url=url[:200])

        collection_id = parsed.collection_id
        selected = getattr(parsed, "selected", None)
        if selected is not None:
            videos = [selected]
            if collection_id:
                self.store.register_collection(
                    collection_id, adapter.name, parsed.collection_title, url, parsed.total or len(parsed.videos)
                )
                self.store.new_items(collection_id, [selected.key])
        elif collection_id:
            self.store.register_collection(
                collection_id, adapter.name, parsed.collection_title, url, parsed.total or len(videos)
            )
            fresh = set(self.store.new_items(collection_id, [v.key for v in videos]))
            if not force:
                # Bulk-check previously seen items. Keep fresh items in the loop
                # so already-ingested videos still appear in the skipped report.
                complete = self.store.existing_keys([v.key for v in videos if v.key not in fresh])
                videos = [v for v in videos if v.key not in complete]

        processed: list[dict] = []
        errors: list[dict] = []
        skipped: list[dict] = []
        for video in videos:
            self._check_cancelled()
            if not force and self.store.has_complete_transcript(video.key):
                skipped.append({"key": video.key, "title": video.title, "reason": "already ingested"})
                continue
            try:
                processed.append(self._process_one(adapter, video, summarize, level, force=force))
            except _JobCancelled:
                raise
            except VideoSeekError as exc:
                errors.append({"key": video.key, "title": video.title, **exc.as_dict()})
            except Exception as exc:  # never let one bad video abort a collection
                errors.append({"key": video.key, "title": video.title, "code": "unexpected", "message": str(exc)[:300]})

        if collection_id and errors:
            self.store.forget_items(collection_id, [item["key"] for item in errors])

        return {
            "collection_id": collection_id,
            "collection_title": parsed.collection_title,
            "total_in_collection": parsed.total or len(parsed.videos),
            "requested": len(videos),
            "processed": processed,
            "skipped": skipped,
            "errors": errors,
        }

    def _process_one(
        self, adapter: SourceAdapter, video: VideoRef, summarize: bool, level: str,
        subtitle_only: bool = False, force: bool = False,
    ) -> dict:
        job_id = uuid.uuid4().hex[:12]
        self._emit(job_id, video.key, "RESOLVE", "PROCESSING", video.title)
        language = "auto"
        source = "platform"
        engine_name = None
        audio_duration = None
        try:
            self._check_cancelled()
            segments, language = adapter.fetch_subtitle(video)
            self._check_cancelled()
            if not segments:
                raise ASRError("platform returned empty subtitles", key=video.key)
            self._emit(job_id, video.key, "SUBTITLE", "READY", f"{len(segments)} cues")
        except VideoSeekError as exc:
            exc.context.setdefault("stage", "subtitle")
            self._emit(job_id, video.key, "SUBTITLE", "FAILED", exc.message)
            if subtitle_only or self.settings.asr_engine == "off":
                raise
            self._emit(job_id, video.key, "AUDIO", "PROCESSING")
            segments, engine_name, audio_duration = self._transcribe_audio(
                lambda wav: adapter.fetch_audio(video, wav), language
            )
            source = "asr"
            self._emit(job_id, video.key, "ASR", "READY", engine_name)
        if not segments:
            raise ASRError("no transcript produced", key=video.key)
        self._check_cancelled()

        count = self.store.save_transcript(video, segments, source, language, force=force,
                                           audio_duration=audio_duration)
        stored = self.store.get_video(video.key)
        self._emit(job_id, video.key, "STORE", "READY", f"{count} cues")

        summary = None
        if summarize and self.llm.enabled:
            self._emit(job_id, video.key, "SUMMARIZE", "PROCESSING")
            summary = self.llm.summarize_segments(segments, video.title, level)
            self.store.save_summary(video.key, level, summary, self.settings.llm_model)
        self._emit(job_id, video.key, "DONE", "READY")
        return {
            "key": video.key, "title": video.title, "segments": count,
            "source": source, "engine": engine_name, "language": language, "duration": stored["duration"], **_quality(stored),
            "timestamp_precision": timing_for_engine(engine_name),
            "summary": summary, "job_id": job_id,
        }

    def _transcribe_audio(
        self, prepare: Callable[[Path], Path], language: str, engine: ASREngine | None = None,
    ) -> tuple[list[Segment], str, float | None]:
        engine = engine or select_engine(self.settings, language)
        # Limit inference and scratch audio to one job per service process.
        with _ASR_LOCK, tempfile.TemporaryDirectory(prefix="videoclue-") as tmp:
            self._check_cancelled()
            try:
                wav = prepare(Path(tmp) / "audio.wav")
            except VideoSeekError as exc:
                exc.context.setdefault("stage", "audio")
                raise
            self._check_cancelled()
            try:
                with wave.open(str(wav), "rb") as audio:
                    duration = audio.getnframes() / audio.getframerate()
            except (OSError, EOFError, wave.Error):
                duration = None
            segments = engine.transcribe(wav, language)
            self._check_cancelled()
            return segments, engine.name, duration

    def import_media(
        self,
        path: str | Path,
        title: str = "",
        language: str = "auto",
        force: bool = False,
        *,
        source_url: str = "",
        author: str = "",
        platform: str = "",
        ingest_method: str = "file",
        persist_local_path: bool = True,
        expected_duration: float = 0.0,
        clip_start: float = 0.0,
    ) -> dict:
        file = Path(path).expanduser().resolve()
        if not file.is_file():
            raise NotFound("file not found", path=str(file))
        if file.suffix.lower() not in MEDIA_SUFFIXES:
            raise ValidationError("unsupported local audio/video extension", suffix=file.suffix)
        language = language.strip().lower() or "auto"
        if language != "auto" and not re.fullmatch(r"[a-z]{2,3}", language):
            raise ValidationError("language must be auto or an ISO language code such as zh or en")
        expected_dur = max(0.0, float(expected_duration or 0.0))
        start_offset = max(0.0, float(clip_start or 0.0))

        clean_source = extract_link(source_url) if source_url.strip() else ""
        local_ref = str(file) if persist_local_path else ""
        method = (ingest_method or "file").strip()[:32] or "file"
        if clean_source:
            ident = canonical_identity(clean_source)
            if ident:
                plat, vid, norm_url = ident
                eff_plat = platform or plat
                if eff_plat == "bilibili":
                    if not self.store.has_transcript(f"bilibili:{vid}"):
                        alt = f"{vid}_p1" if "_p" not in vid else (vid[:-3] if vid.endswith("_p1") else "")
                        if alt:
                            try:
                                self.store.get_video(f"bilibili:{alt}")
                                vid = alt
                            except Exception:
                                pass
                video = VideoRef(
                    eff_plat, vid, norm_url, title or vid,
                    duration=expected_dur,
                    author=author.strip(), local_path=local_ref, ingest_method=method,
                )
            else:
                plat_clean = re.sub(r"[^a-z0-9_-]", "", (platform or "web").strip().lower()) or "web"
                page_hash = hashlib.sha256(clean_source.encode("utf-8")).hexdigest()[:8]
                media_hash = _file_sha256(file)[:16]
                vid = f"web-{page_hash}-{media_hash}"
                video = VideoRef(
                    plat_clean, vid, clean_source, title or file.stem,
                    duration=expected_dur,
                    author=author.strip(), local_path=local_ref, ingest_method=method,
                )
        else:
            stat = file.stat()
            fingerprint = f"{file.as_uri()}|{stat.st_size}|{stat.st_mtime_ns}"
            digest = hashlib.sha256(fingerprint.encode()).hexdigest()[:20]
            video = VideoRef(
                "local", f"media-{digest}", file.as_uri(), title or file.stem,
                duration=expected_dur,
                author=author.strip(), local_path=local_ref, ingest_method=method,
            )

        engine = select_engine(self.settings, language)
        settings = self.settings
        options = {
            "qwen-mlx": (settings.qwen_mlx_model, settings.qwen_mlx_aligner),
            "qwen-onnx": (settings.qwen_onnx_dir,),
            "qwen-crisp": (settings.crisp_model, settings.crisp_quant, settings.crisp_aligner, settings.crisp_gpu),
            "mlx-whisper": (settings.asr_mlx_model,),
            "faster-whisper": (settings.asr_faster_model, settings.asr_faster_device),
            "openai": (settings.asr_model, settings.asr_base_url, settings.asr_max_mb, settings.asr_split_minutes),
        }
        signature = hashlib.sha256(json.dumps(
            [language, engine.name, options.get(engine.name, ())],
        ).encode()).hexdigest()
        metadata = {"key": video.key, "source": "asr", "engine": engine.name,
                    "timestamp_precision": timing_for_engine(engine.name), "language": language,
                    "ingest_method": method}
        self._check_cancelled()
        with _ASR_LOCK:
            self._check_cancelled()
            cached = None if force else self.store.cached_media(video.key, signature)
            if (cached and cached["quality"] not in INCOMPLETE_QUALITIES
                    and not (cached["ingest_method"] == "browser_audio" and method != "browser_audio")):
                # New files are measured after normalization. Probe only before cache reuse.
                incoming_dur = _probe_media_duration(settings.ffmpeg_bin, file)
                cached_dur = float(cached.get("audio_duration") or cached.get("duration") or 0.0)
                incoming_longer = (
                    (incoming_dur is not None and cached_dur > 0
                     and incoming_dur > cached_dur * 1.05 and incoming_dur - cached_dur >= 0.5)
                    or (expected_dur > 0 and cached_dur > 0
                        and expected_dur > cached_dur * 1.05 and expected_dur - cached_dur >= 0.5)
                )
                if not incoming_longer:
                    dur_matches = (
                        cached_dur <= 0 or incoming_dur is None
                        or abs(incoming_dur - cached_dur) <= max(2.0, cached_dur * 0.10)
                    )
                    if persist_local_path and local_ref and dur_matches and cached.get("local_path") != local_ref:
                        self.store.update_local_path(video.key, local_ref)
                    return {**metadata, "title": cached["title"], "duration": cached["duration"],
                            "segments": cached["segment_count"], "cached": True, **_quality(cached)}
            segments, _, audio_duration = self._transcribe_audio(
                lambda wav: normalize_audio(settings, file, wav), language, engine,
            )
            self._check_cancelled()
            if not segments:
                raise ASRError("no speech transcript produced", path=str(file))
            if start_offset > 0:
                segments = [
                    Segment(s.start + start_offset, s.end + start_offset, s.text, s.speaker)
                    for s in segments
                ]
            if expected_dur > 0:
                video.duration = expected_dur
            elif method != "browser_audio":
                video.duration = audio_duration or 0
            self._check_cancelled()
            count = self.store.save_transcript(
                video, segments, "asr", language, media_signature=signature,
                audio_duration=audio_duration, force=force, clip_start=start_offset,
            )
            stored = self.store.get_video(video.key)
        return {**metadata, "title": stored["title"], "segments": count,
                "duration": stored["duration"], "cached": False, **_quality(stored)}

    def import_file(self, path: str | Path, title: str = "") -> dict:
        """Offline ingestion of a local SRT/VTT/JSON/TXT file (also used for smoke tests)."""
        file = Path(path).expanduser().resolve()
        if not file.is_file():
            raise NotFound("file not found", path=str(file))
        if file.suffix.lower() not in {".srt", ".vtt", ".json", ".txt"}:
            raise ValidationError("unsupported subtitle extension; use transcribe for audio/video",
                                  suffix=file.suffix)
        text = _read_text(file)
        if file.suffix.lower() in (".srt", ".vtt", ".json"):
            segments = sub.parse_auto(text)
        else:
            lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
            segments = [Segment(i * 3.0, i * 3.0 + 3.0, ln) for i, ln in enumerate(lines)]
            segments = sub.normalize(segments)
        if not segments:
            raise VideoSeekError("file contains no subtitle lines", path=str(file))
        video = VideoRef(
            platform="local", video_id=re.sub(r"[^A-Za-z0-9_-]", "_", file.stem)[:80],
            url=file.as_uri(), title=title or file.stem,
        )
        count = self.store.save_transcript(video, segments, "local", "auto")
        return {"key": video.key, "title": video.title, "segments": count, "source": "local"}

    # ---- reading ------------------------------------------------------------
    def subtitles(
        self, key: str, group_size: int = 5, limit: int | None = None, offset: int = 0,
        *, start_seconds: float = 0, end_seconds: float | None = None, compact: bool = False,
    ) -> dict:
        start = _seconds(start_seconds, "start_seconds")
        end = None if end_seconds is None else _seconds(end_seconds, "end_seconds")
        if end is not None and end <= start:
            raise ValidationError("end_seconds must exceed start_seconds")
        video = self.store.get_video(key)
        offset = max(0, offset)
        if limit is not None:
            limit = max(1, min(limit, 200))
        segments = self.store.get_segments(key, limit + 1 if limit else -1, offset,
                                           start_seconds=start, end_seconds=end)
        payload = {}
        if limit:
            more = len(segments) > limit
            segments = segments[:limit]
            payload.update(offset=offset, next_offset=offset + limit if more else None)
        if compact:
            payload.update(key=key, quality=video["quality"])
        else:
            payload.update(video=video, groups=[g.to_dict() for g in sub.group(segments, group_size)],
                           summary=self.store.get_summary(key, "balanced"))
        payload["segments"] = [seg.to_dict() for seg in segments]
        return payload

    def search(self, query: str, key: str | None = None, limit: int = 50, *,
               mode: str = "auto", context_seconds: float = 0, compact: bool = False) -> list[dict]:
        seconds = _seconds(context_seconds, "context_seconds")
        hits = self.store.search(query, key, limit, mode)
        if compact:
            for hit in hits:
                hit.pop("snip", None)
        if not seconds or not hits:
            return hits
        # Keep the original hit order. Overlapping windows share one context.
        owner = None
        ordered = sorted(enumerate(hits), key=lambda pair: (pair[1]["video_key"], pair[1]["start"]))
        for index, hit in ordered:
            left, right = max(0, hit["start"] - seconds), hit["end"] + seconds
            if owner and owner["video_key"] == hit["video_key"] and left <= owner["context_end"]:
                owner["context_end"] = max(owner["context_end"], right)
                hit["context_ref"] = owner["context_id"]
            else:
                owner = hit
                owner.update(context_start=left, context_end=right, context_id=index)
        for hit in hits:
            if "context_id" in hit:
                cues = self.store.get_segments(hit["video_key"], start_seconds=hit["context_start"],
                                               end_seconds=hit["context_end"])
                hit["context"] = [cue.to_dict() for cue in cues]
        return hits

    def summarize(self, key: str, level: str = "balanced", force: bool = False) -> dict:
        cached = None if force else self.store.get_summary(key, level)
        if cached:
            return {"key": key, "level": level, "summary": cached, "cached": True}
        segments = self.store.get_segments(key)
        if not segments:
            raise NotFound("no transcript for this video", key=key)
        title = self.store.get_video(key).get("title", "")
        summary = self.llm.summarize_segments(segments, title, level)
        self.store.save_summary(key, level, summary, self.settings.llm_model)
        return {"key": key, "level": level, "summary": summary, "cached": False}

    def batch_summary(self, collection_id: str, level: str = "balanced", force: bool = False) -> dict:
        cached = None if force else self.store.get_summary(collection_id, f"batch:{level}")
        if cached:
            return {"collection_id": collection_id, "summary": cached, "videos": 0, "cached": True}
        videos = self.store.list_videos(collection_id=collection_id)
        if not videos:
            raise NotFound("collection has no ingested videos", id=collection_id)
        items: list[dict] = []
        for index, video in enumerate(videos, 1):
            summary = None if force else self.store.get_summary(video["key"], level)
            if not summary:
                if not self.llm.enabled:
                    raise LLMError("LLM not configured; cannot summarize collection")
                summary = self.llm.summarize_segments(
                    self.store.get_segments(video["key"]), video["title"] or f"第{index}集", level
                )
                self.store.save_summary(video["key"], level, summary, self.settings.llm_model)
            items.append({"title": f"第{index}集 {video['title']}", "summary": summary})
        digest = self.llm.batch_summary(items)
        self.store.save_summary(collection_id, f"batch:{level}", digest, self.settings.llm_model)
        return {"collection_id": collection_id, "summary": digest, "videos": len(items), "cached": False}

    def ask(self, question: str, key: str | None = None, limit: int = 25) -> dict:
        hits = self.store.search(question, key, limit)
        used_search = bool(hits)
        if not hits:
            if key:
                segments = self.store.get_segments(key)
                hits = [{"start": s.start, "end": s.end, "text": s.text} for s in segments[:limit]]
            else:
                hits = self.store.sample_segments(limit)
        if not hits:
            raise NotFound("no transcript available to answer from", key=key or "")
        context = "\n".join(
            f"[{sub.format_time(float(h['start']))}] {h['text']}" for h in hits
        )
        title = self.store.get_video(key)["title"] if key else "合集"
        answer = self.llm.ask(question, context, title)
        return {
            "answer": answer, "title": title, "used_search": used_search,
            "citations": [{"start": h["start"], "label": sub.format_time(float(h["start"]))} for h in hits[:20]],
        }

    def export(self, key: str | None = None, fmt: str = "srt", *, collection_id: str | None = None,
               author: str | None = None, keys: list[str] | None = None) -> tuple[str, str]:
        if sum(value is not None for value in (key, collection_id, author, keys)) != 1 or not any(
            (key, collection_id, author, keys)
        ):
            raise ValidationError("choose one of key, collection_id, author or keys")
        if not key:
            if fmt != "md":
                raise ValidationError("multi-video export requires md")
            if keys:
                if not isinstance(keys, list) or not all(isinstance(k, str) and k for k in keys):
                    raise ValidationError("keys must be a list of video keys")
                videos = [self.store.get_video(k) for k in dict.fromkeys(keys)]
            else:
                videos = self.store.export_videos(collection_id, author)
            if not videos:
                raise NotFound("no videos matched the export")
            lines = [f"# {author or collection_id or 'VideoClue'}", "", "## 目录", ""]
            for i, video in enumerate(videos, 1):
                lines.append(f"{i}. [{video['title']}](#video-{i})")
            for i, (video, cues) in enumerate(self.store.export_segments(videos), 1):
                content = sub.to_md(video["title"], cues, video_url=video["url"], section=True)
                lines.extend(["", f'<a id="video-{i}"></a>', "",
                              f"## {video['title']}", "",
                              f"{video['published_at']} · {video['transcript_source']} · {video['quality']}",
                              "", content])
            return "\n".join(lines), "text/markdown; charset=utf-8"
        segments = self.store.get_segments(key)
        video = self.store.get_video(key)
        title = video.get("title", key)
        video_url = video.get("url", "")
        summary = self.store.get_summary(key, "balanced") or ""
        if fmt == "srt":
            return sub.to_srt(segments), "application/x-subrip"
        if fmt == "txt":
            return sub.to_txt(segments), "text/plain; charset=utf-8"
        if fmt == "md":
            return sub.to_md(title, segments, summary, video_url=video_url), "text/markdown; charset=utf-8"
        raise VideoSeekError("unsupported export format", fmt=fmt)

    def capture_frame(self, path_or_key: str, seconds: float, out_path: str | None = None) -> dict:
        """Capture a single video frame at `seconds` from a local media path or ingested local video key."""
        raw = (path_or_key or "").strip()
        if not raw:
            raise ValidationError("path_or_key is required")
        sec = float(seconds)
        if sec < 0:
            raise ValidationError("seconds must be >= 0", seconds=sec)
        source = Path(raw).expanduser()
        if not source.is_file():
            video = self.store.get_video(raw)
            local_path = str(video.get("local_path") or "").strip()
            if local_path:
                source = Path(local_path).expanduser()
            else:
                url = str(video.get("url") or "")
                if not url.startswith("file://"):
                    raise ValidationError("capture_frame only supports local video files", key=raw)
                parsed = urllib.parse.urlsplit(url)
                source = Path(urllib.request.url2pathname(parsed.path))
        source = source.resolve()
        if not source.is_file():
            raise NotFound("video file not found", path=str(source))
        if out_path and out_path.strip():
            dest = Path(out_path).expanduser().resolve()
        else:
            stem = re.sub(r"[^A-Za-z0-9_-]", "_", source.stem).strip("_")[:32] or "frame"
            src_hash = hashlib.sha256(str(source).encode("utf-8")).hexdigest()[:8]
            ms = int(round(sec * 1000))
            dest = self.settings.data_dir / "frames" / f"{stem}_{src_hash}_{ms}ms.jpg"
        saved = _capture_frame(self.settings, source, sec, dest)
        return {
            "source": str(source),
            "seconds": sec,
            "label": sub.format_time(sec),
            "file": str(saved.resolve()),
            "bytes": saved.stat().st_size,
        }

    def collections(self) -> list[dict]:
        return self.store.list_collections()

    def videos(self, collection_id: str | None = None) -> list[dict]:
        return self.store.list_videos(collection_id)

    def delete_video(self, key: str) -> dict:
        key = (key or "").strip()
        if not key:
            raise ValidationError("key is required")
        deleted = self.store.delete_video(key)
        if not deleted:
            raise NotFound("video not found", key=key)
        return {"key": key, "deleted": True}

    def jobs(self, limit: int = 100) -> list[dict]:
        return self.store.list_jobs(limit)

    def capabilities(self) -> dict:
        caps = self.settings.capabilities() | {"fts5": self.store.fts_enabled}
        try:
            engine = select_engine(self.settings, "auto").name
            caps["asr_engine_available"] = engine
            caps["asr_timestamp_precision"] = timing_for_engine(engine)
            caps["asr_engine_reason"] = ""
        except ASRError as exc:
            caps["asr_engine_available"] = None
            detail = exc.context.get("detail")
            caps["asr_engine_reason"] = f"{exc.message}: {detail}" if detail else exc.message
        return caps

    def stats(self) -> dict:
        return self.store.stats()
