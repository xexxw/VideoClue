"""Orchestration: subtitle-first -> ASR fallback -> persist -> summarize -> batch/QA."""
from __future__ import annotations

import hashlib
import json
import re
import tempfile
import threading
import uuid
from pathlib import Path
from typing import Callable

from .adapters.media import normalize_audio
from .adapters.base import SourceAdapter
from .adapters.router import resolve
from .asr import ASREngine, select_engine
from .asr_profiles import timing_for_engine
from .config import Settings, load_settings
from .errors import ASRError, LLMError, NotFound, RateLimited, ValidationError, VideoSeekError
from .http import HttpClient
from .llm import BRIDGE_JOB_ID, LLMClient
from .models import Segment, VideoRef
from .store import Store
from . import subtitles as sub

ProgressFn = Callable[[dict], None]
MEDIA_SUFFIXES = frozenset({
    ".aac", ".aif", ".aiff", ".caf", ".flac", ".m4a", ".m4v", ".mkv", ".mov",
    ".mp3", ".mp4", ".ogg", ".opus", ".wav", ".webm", ".wma", ".wmv",
})
_ASR_LOCK = threading.RLock()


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
        self._job_slots = threading.BoundedSemaphore(4)

    def on_progress(self, fn: ProgressFn) -> None:
        self._listeners.append(fn)

    def _emit(self, job_id: str, key: str, stage: str, status: str, message: str = "") -> None:
        self.store.set_job(job_id, key, stage, status, message)
        event = {"job_id": job_id, "key": key, "stage": stage, "status": status, "message": message}
        for fn in list(self._listeners):
            try:
                fn(event)
            except Exception:
                pass  # a broken SSE client must not break processing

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
                result = run()
                status = "PARTIAL" if result.get("errors") else "READY"
                entry = {"status": status, "result": result, "error": None}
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
                self._emit(job_id, label, "DONE", entry["status"], message)
            finally:
                with self._job_lock:
                    self._job_results[job_id] = entry
                self._job_slots.release()

        try:
            with self._job_lock:
                completed = [key for key, entry in self._job_results.items()
                             if entry["status"] != "PROCESSING"]
                for key in completed[:-63]:
                    del self._job_results[key]
                self._job_results[job_id] = {"status": "PROCESSING", "result": None, "error": None}
            self._emit(job_id, label, "REQUEST", "PROCESSING", "queued")
            threading.Thread(target=runner, name=f"vs-job-{job_id}", daemon=True).start()
        except Exception:
            with self._job_lock:
                self._job_results.pop(job_id, None)
            self._job_slots.release()
            raise
        return job_id

    def get_job_result(self, job_id: str) -> dict | None:
        """Return {'status','result','error'} for an async job, or None if unknown."""
        with self._job_lock:
            entry = self._job_results.get(job_id)
            return dict(entry) if entry else None

    # ---- ingestion ----------------------------------------------------------
    def process_url(
        self, url: str, force: bool = False, summarize: bool = False, level: str = "balanced"
    ) -> dict:
        adapter = resolve(url, self.settings, self.client)
        parsed = adapter.parse(url)
        videos = parsed.videos
        if not videos:
            raise VideoSeekError("no videos resolved from link", url=url[:200])

        collection_id = parsed.collection_id
        if collection_id:
            self.store.register_collection(
                collection_id, adapter.name, parsed.collection_title, url, parsed.total or len(videos)
            )
            fresh = set(self.store.new_items(collection_id, [v.key for v in videos]))
            if not force:
                videos = [v for v in parsed.videos if v.key in fresh]

        processed: list[dict] = []
        errors: list[dict] = []
        skipped: list[dict] = []
        for video in videos:
            if not force and self.store.has_transcript(video.key):
                skipped.append({"key": video.key, "title": video.title, "reason": "already ingested"})
                continue
            try:
                processed.append(self._process_one(adapter, video, summarize, level))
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
        self, adapter: SourceAdapter, video: VideoRef, summarize: bool, level: str
    ) -> dict:
        job_id = uuid.uuid4().hex[:12]
        self._emit(job_id, video.key, "RESOLVE", "PROCESSING", video.title)
        language = "auto"
        source = "platform"
        engine_name = None
        try:
            segments, language = adapter.fetch_subtitle(video)
            if not segments:
                raise ASRError("platform returned empty subtitles", key=video.key)
            self._emit(job_id, video.key, "SUBTITLE", "READY", f"{len(segments)} cues")
        except VideoSeekError as exc:
            self._emit(job_id, video.key, "SUBTITLE", "FAILED", exc.message)
            if self.settings.asr_engine == "off":
                raise
            self._emit(job_id, video.key, "AUDIO", "PROCESSING")
            segments, engine_name = self._transcribe_audio(
                lambda wav: adapter.fetch_audio(video, wav), language
            )
            source = "asr"
            self._emit(job_id, video.key, "ASR", "READY", engine_name)
        if not segments:
            raise ASRError("no transcript produced", key=video.key)

        count = self.store.save_transcript(video, segments, source, language)
        self._emit(job_id, video.key, "STORE", "READY", f"{count} cues")

        summary = None
        if summarize and self.llm.enabled:
            self._emit(job_id, video.key, "SUMMARIZE", "PROCESSING")
            summary = self.llm.summarize_segments(segments, video.title, level)
            self.store.save_summary(video.key, level, summary, self.settings.llm_model)
        self._emit(job_id, video.key, "DONE", "READY")
        return {
            "key": video.key, "title": video.title, "segments": count,
            "source": source, "engine": engine_name, "language": language, "duration": segments[-1].end,
            "timestamp_precision": timing_for_engine(engine_name),
            "summary": summary, "job_id": job_id,
        }

    def _transcribe_audio(
        self, prepare: Callable[[Path], Path], language: str, engine: ASREngine | None = None,
    ) -> tuple[list[Segment], str]:
        engine = engine or select_engine(self.settings, language)
        # Limit inference and scratch audio to one job per service process.
        with _ASR_LOCK, tempfile.TemporaryDirectory(prefix="shengji-", dir=self.settings.data_dir) as tmp:
            wav = prepare(Path(tmp) / "audio.wav")
            return engine.transcribe(wav, language), engine.name

    def import_media(
        self, path: str | Path, title: str = "", language: str = "auto", force: bool = False,
    ) -> dict:
        file = Path(path).expanduser().resolve()
        if not file.is_file():
            raise NotFound("file not found", path=str(file))
        if file.suffix.lower() not in MEDIA_SUFFIXES:
            raise ValidationError("unsupported local audio/video extension", suffix=file.suffix)
        language = language.strip().lower() or "auto"
        if language != "auto" and not re.fullmatch(r"[a-z]{2,3}", language):
            raise ValidationError("language must be auto or an ISO language code such as zh or en")
        stat = file.stat()
        fingerprint = f"{file.as_uri()}|{stat.st_size}|{stat.st_mtime_ns}"
        digest = hashlib.sha256(fingerprint.encode()).hexdigest()[:20]
        video = VideoRef("local", f"media-{digest}", file.as_uri(), title or file.stem)

        engine = select_engine(self.settings, language)
        settings = self.settings
        options = {
            "qwen-mlx": (settings.qwen_mlx_model, settings.qwen_mlx_aligner),
            "qwen-onnx": (settings.qwen_onnx_dir,),
            "qwen-crisp": (settings.crisp_model, settings.crisp_quant, settings.crisp_aligner, settings.crisp_gpu),
            "mlx-whisper": (settings.asr_mlx_model,),
            "faster-whisper": (settings.asr_faster_model, settings.asr_faster_device),
            "whisper-local": (settings.asr_whisper_model, settings.asr_device),
            "openai": (settings.asr_model, settings.asr_base_url, settings.asr_max_mb, settings.asr_split_minutes),
        }
        signature = hashlib.sha256(json.dumps(
            [language, engine.name, options.get(engine.name, ())],
        ).encode()).hexdigest()
        metadata = {"key": video.key, "source": "asr", "engine": engine.name,
                    "timestamp_precision": timing_for_engine(engine.name), "language": language}
        with _ASR_LOCK:
            cached = None if force else self.store.cached_media(video.key, signature)
            if cached:
                return {**metadata, "title": cached["title"], "duration": cached["duration"],
                        "segments": cached["segment_count"], "cached": True}
            segments, _ = self._transcribe_audio(
                lambda wav: normalize_audio(settings, file, wav), language, engine,
            )
            if not segments:
                raise ASRError("no speech transcript produced", path=str(file))
            count = self.store.save_transcript(video, segments, "asr", language, media_signature=signature)
        return {**metadata, "title": video.title, "segments": count,
                "duration": segments[-1].end, "cached": False}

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
    ) -> dict:
        video = self.store.get_video(key)
        next_offset = None
        if limit is None:
            segments = self.store.get_segments(key)
        else:
            limit = max(1, min(limit, 200))
            offset = max(0, offset)
            segments = self.store.get_segments(key, limit + 1, offset)
            if len(segments) > limit:
                next_offset = offset + limit
                segments.pop()
        payload = {
            "video": video,
            "groups": [g.to_dict() for g in sub.group(segments, group_size)],
            "segments": [s.to_dict() for s in segments],
            "summary": self.store.get_summary(key, "balanced"),
        }
        if limit is not None:
            payload.update(offset=offset, next_offset=next_offset)
        return payload

    def search(self, query: str, key: str | None = None, limit: int = 50) -> list[dict]:
        return self.store.search(query, key, limit)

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

    def export(self, key: str, fmt: str = "srt") -> tuple[str, str]:
        segments = self.store.get_segments(key)
        title = self.store.get_video(key).get("title", key)
        summary = self.store.get_summary(key, "balanced") or ""
        if fmt == "srt":
            return sub.to_srt(segments), "application/x-subrip"
        if fmt == "txt":
            return sub.to_txt(segments), "text/plain; charset=utf-8"
        if fmt == "md":
            return sub.to_md(title, segments, summary), "text/markdown; charset=utf-8"
        raise VideoSeekError("unsupported export format", fmt=fmt)

    def collections(self) -> list[dict]:
        return self.store.list_collections()

    def videos(self, collection_id: str | None = None) -> list[dict]:
        return self.store.list_videos(collection_id)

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
