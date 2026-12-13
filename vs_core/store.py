"""SQLite persistence: transcripts, FTS5 search, job state machine, collection sync."""
from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from .adapters.share import canonical_identity
from .errors import NotFound, ValidationError
from .models import Segment, VideoRef, format_time

_SCHEMA = """
CREATE TABLE IF NOT EXISTS videos (
    key TEXT PRIMARY KEY,
    platform TEXT NOT NULL,
    video_id TEXT NOT NULL,
    url TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    duration REAL NOT NULL DEFAULT 0,
    cid TEXT,
    collection_id TEXT,
    collection_title TEXT,
    page INTEGER NOT NULL DEFAULT 1,
    author TEXT NOT NULL DEFAULT '',
    published_at TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    transcript_source TEXT,
    language TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS media_cache (
    video_key TEXT PRIMARY KEY REFERENCES videos(key) ON DELETE CASCADE,
    signature TEXT NOT NULL,
    segment_count INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS segments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    video_key TEXT NOT NULL REFERENCES videos(key) ON DELETE CASCADE,
    start REAL NOT NULL,
    end REAL NOT NULL,
    text TEXT NOT NULL,
    speaker TEXT
);
CREATE INDEX IF NOT EXISTS idx_segments_video ON segments(video_key, start);
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    video_key TEXT NOT NULL,
    stage TEXT NOT NULL,
    status TEXT NOT NULL,
    message TEXT NOT NULL DEFAULT '',
    progress_json TEXT NOT NULL DEFAULT '',
    owner_pid INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS summaries (
    video_key TEXT NOT NULL,
    level TEXT NOT NULL,
    content TEXT NOT NULL,
    model TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (video_key, level)
);
CREATE TABLE IF NOT EXISTS collections (
    id TEXT PRIMARY KEY,
    platform TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL DEFAULT '',
    total INTEGER NOT NULL DEFAULT 0,
    last_sync TEXT
);
CREATE TABLE IF NOT EXISTS collection_items (
    collection_id TEXT NOT NULL,
    video_key TEXT NOT NULL,
    PRIMARY KEY (collection_id, video_key)
);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


_CJK_RUN = re.compile(r"[\u4e00-\u9fff]+")
_WORD = re.compile(r"[A-Za-z0-9_]+")
_STOP_WORDS = {"the", "and", "for", "what", "how", "why", "with", "this", "that"}
_FTS_TOKEN = re.compile(r"\S+")


def _fts_match(query: str) -> str:
    """Quote tokens as FTS5 phrases so AND/OR/quotes become literals, not syntax."""
    tokens = [t for t in _FTS_TOKEN.findall(query) if t.replace('"', "")][:8]
    return " OR ".join('"' + token.replace('"', '""') + '"' for token in tokens)


def _search_terms(query: str) -> list[str]:
    """Chinese whole-sentence queries never match subtitle cues; expand to terms."""
    terms = [query]
    for match in _CJK_RUN.finditer(query):
        run = match.group(0)
        if len(run) >= 4:
            for i in range(min(len(run) - 1, 10)):
                terms.append(run[i : i + 2])
        elif len(run) >= 2:
            terms.append(run)
    for match in _WORD.finditer(query):
        word = match.group(0)
        if len(word) >= 3 and word.lower() not in _STOP_WORDS:
            terms.append(word)
    seen: set[str] = set()
    unique: list[str] = []
    for term in terms:
        if term and term not in seen:
            seen.add(term)
            unique.append(term)
    return unique[:16]


_DB_LOCKS_GUARD = threading.Lock()
_DB_LOCKS: dict[str, threading.RLock] = {}


def _db_lock(path: Path) -> threading.RLock:
    key = str(path.resolve())
    with _DB_LOCKS_GUARD:
        lock = _DB_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _DB_LOCKS[key] = lock
        return lock


INCOMPLETE_QUALITIES = ("suspected_partial", "partial_recording")
_COMPLETE_TRANSCRIPT_FILTER = (
    "COALESCE(quality, '') NOT IN ('suspected_partial', 'partial_recording')"
)


class Store:
    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = _db_lock(self.db_path)
        self.fts_enabled = False
        self.fts_tokenizer = ""
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(_SCHEMA)
            conn.execute("BEGIN IMMEDIATE")  # Serialize additive migrations across processes.
            self._ensure_columns(conn, "videos", {
                "author": "TEXT NOT NULL DEFAULT ''",
                "published_at": "TEXT NOT NULL DEFAULT ''",
                "description": "TEXT NOT NULL DEFAULT ''",
                "quality": "TEXT NOT NULL DEFAULT 'unknown'",
                "coverage": "REAL",
                "audio_duration": "REAL",
                "transcript_end": "REAL",
                "local_path": "TEXT NOT NULL DEFAULT ''",
                "ingest_method": "TEXT NOT NULL DEFAULT ''",
            })
            self._ensure_columns(conn, "jobs", {
                "progress_json": "TEXT NOT NULL DEFAULT ''",
                "owner_pid": "INTEGER NOT NULL DEFAULT 0",
            })
            for tokenizer in ("trigram", "unicode61"):
                try:
                    conn.execute(
                        "CREATE VIRTUAL TABLE IF NOT EXISTS segments_fts "
                        f"USING fts5(text, video_key UNINDEXED, start UNINDEXED, tokenize='{tokenizer}')"
                    )
                    self.fts_enabled = True
                    self.fts_tokenizer = self._detect_fts_tokenizer(conn) or tokenizer
                    break
                except sqlite3.OperationalError:
                    continue
            if self.fts_enabled:
                indexed = conn.execute("SELECT COUNT(*) FROM segments_fts").fetchone()[0]
                stored = conn.execute("SELECT COUNT(*) FROM segments").fetchone()[0]
                if indexed != stored:
                    self._rebuild_fts(conn)  # FTS5 became available after data was written

    @staticmethod
    def _detect_fts_tokenizer(conn: sqlite3.Connection) -> str:
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='segments_fts'"
        ).fetchone()
        if not row or not row[0]:
            return ""
        match = re.search(r"tokenize\s*=\s*['\"]?([A-Za-z0-9_]+)", row[0], re.I)
        return match.group(1).lower() if match else "unicode61"

    @staticmethod
    def _ensure_columns(conn: sqlite3.Connection, table: str, columns: dict[str, str]) -> None:
        existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        for name, ddl in columns.items():
            if name not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")

    @staticmethod
    def _rebuild_fts(conn: sqlite3.Connection) -> int:
        conn.execute("DELETE FROM segments_fts")
        conn.execute(
            "INSERT INTO segments_fts(rowid,text,video_key,start) "
            "SELECT id,text,video_key,start FROM segments"
        )
        return conn.execute("SELECT COUNT(*) FROM segments").fetchone()[0]

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        # Serialize open/commit/close per DB path within this process so Windows
        # NTFS does not hit WAL/SHM DELETE_PENDING (SQLITE_READONLY) across threads.
        with self._lock:
            # sqlite3's own `with conn` only manages the transaction, not the handle.
            # Without an explicit close, Windows keeps the DB file locked.
            conn = sqlite3.connect(self.db_path, timeout=15)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout=15000")
            conn.execute("PRAGMA foreign_keys=ON")
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    def reindex_fts(self) -> int:
        """Rebuild the FTS index from segments (repairs drift after schema/tool changes)."""
        if not self.fts_enabled:
            return 0
        with self._connect() as conn:
            return self._rebuild_fts(conn)

    # ---- videos -------------------------------------------------------------
    def upsert_video(self, video: VideoRef, source: str = "", language: str = "") -> None:
        with self._connect() as conn:
            self._upsert_video(conn, video, source, language)

    @staticmethod
    def _upsert_video(conn: sqlite3.Connection, video: VideoRef, source: str, language: str) -> None:
        conn.execute(
            """INSERT INTO videos
               (key, platform, video_id, url, title, duration, cid, collection_id,
                collection_title, page, author, published_at, description,
                local_path, ingest_method, transcript_source, language, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(key) DO UPDATE SET
                 title=COALESCE(NULLIF(excluded.title,''), videos.title),
                 url=COALESCE(NULLIF(excluded.url,''), videos.url),
                 duration=CASE WHEN excluded.duration > 0 THEN excluded.duration ELSE videos.duration END,
                 cid=COALESCE(NULLIF(excluded.cid,''), videos.cid),
                 collection_id=COALESCE(excluded.collection_id, videos.collection_id),
                 collection_title=COALESCE(excluded.collection_title, videos.collection_title),
                 author=COALESCE(NULLIF(excluded.author,''), videos.author),
                 published_at=COALESCE(NULLIF(excluded.published_at,''), videos.published_at),
                 description=COALESCE(NULLIF(excluded.description,''), videos.description),
                 local_path=COALESCE(NULLIF(excluded.local_path,''), videos.local_path),
                 ingest_method=COALESCE(NULLIF(excluded.ingest_method,''), videos.ingest_method),
                 transcript_source=COALESCE(NULLIF(excluded.transcript_source,''), videos.transcript_source),
                 language=COALESCE(NULLIF(excluded.language,''), videos.language),
                 updated_at=excluded.updated_at""",
            (
                video.key, video.platform, video.video_id, video.url, video.title,
                video.duration, video.cid, video.collection_id, video.collection_title,
                video.page, video.author, video.published_at, video.description[:2000],
                video.local_path, video.ingest_method, source, language, _now(),
            ),
        )

    def get_video(self, key: str) -> dict:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM videos WHERE key=?", (key,)).fetchone()
        if row is None:
            raise NotFound("video not processed yet", key=key)
        return dict(row)

    def list_videos(self, collection_id: str | None = None, limit: int = 500) -> list[dict]:
        limit = max(1, min(int(limit), 2000))
        with self._connect() as conn:
            if collection_id:
                rows = conn.execute(
                    "SELECT * FROM videos WHERE collection_id=? ORDER BY page, key LIMIT ?",
                    (collection_id, limit),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM videos ORDER BY updated_at DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

    # ---- transcripts -------------------------------------------------------
    def save_transcript(self, video: VideoRef, segments: list[Segment], source: str, language: str = "",
                        *, media_signature: str | None = None, force: bool = False,
                        audio_duration: float | None = None, clip_start: float = 0.0) -> int:
        with self._connect() as conn:
            # Serialize the quality comparison and replacement across processes.
            conn.execute("BEGIN IMMEDIATE")
            old = conn.execute("SELECT duration,coverage,quality,audio_duration FROM videos WHERE key=?",
                               (video.key,)).fetchone()
            # Unknown durations used to be filled from the last cue, not the media.
            known_duration = old and old["coverage"] is not None and video.platform != "local"
            old_expected = float(old["duration"] or 0.0) if (known_duration and not force) else 0.0
            expected = max(float(video.duration or 0.0), old_expected)
            end = max((seg.end for seg in segments), default=0.0)
            is_clip_recording = video.ingest_method == "browser_audio" or clip_start > 0
            measured = (
                audio_duration
                if (is_clip_recording and audio_duration is not None)
                else (end if audio_duration is None else min(end, audio_duration))
            )
            coverage = min(measured / expected, 1.0) if expected else None
            if is_clip_recording:
                if coverage is None or clip_start > 0:
                    quality = "partial_recording"
                elif measured < expected * 0.70:
                    quality = "suspected_partial"
                elif measured < expected * 0.95:
                    quality = "partial_recording"
                else:
                    quality = "complete"
            elif coverage is None:
                quality = "unknown"
            elif measured < expected * 0.70:
                quality = "suspected_partial"
            else:
                quality = "complete"
            if old and not force:
                old_quality = old["quality"] or ""
                if old_quality == "complete" and quality in INCOMPLETE_QUALITIES:
                    raise ValidationError(
                        "Incomplete or partial transcript cannot replace an existing complete transcript. "
                        "Use force to replace it.",
                        reason="previous_transcript_kept", coverage=coverage,
                        quality=quality, stage="store",
                    )
                if old_quality == "complete" and audio_duration is not None and audio_duration > 0:
                    ref_dur = max(
                        float(old["duration"] or 0.0) if known_duration else 0.0,
                        float(old["audio_duration"] or 0.0),
                    )
                    if ref_dur > 0:
                        # Allow minor container/re-encoding padding (<=5%, capped at 15s, 0.3s floor),
                        # while rejecting genuinely truncated media even on long recordings.
                        tol = max(0.3, min(ref_dur * 0.05, 15.0))
                        if audio_duration < ref_dur - tol:
                            raise ValidationError(
                                "Shorter media cannot replace an existing complete transcript. "
                                "Use force to replace it.",
                                reason="previous_transcript_kept",
                                coverage=min(audio_duration / ref_dur, 1.0),
                                quality="suspected_partial",
                                stage="store",
                            )
                if expected and measured < expected * 0.70 and old_quality not in INCOMPLETE_QUALITIES:
                    previous = conn.execute("SELECT MAX(end) FROM segments WHERE video_key=?",
                                            (video.key,)).fetchone()[0]
                    if previous and previous >= 0.85 * expected:
                        raise ValidationError("Shorter transcript rejected. Use force to replace it.",
                                              reason="previous_transcript_kept", coverage=coverage,
                                              quality=quality, stage="store")
                if old_quality in INCOMPLETE_QUALITIES and quality in INCOMPLETE_QUALITIES:
                    prev_max = conn.execute("SELECT MAX(end) FROM segments WHERE video_key=?",
                                            (video.key,)).fetchone()[0]
                    old_measured = float(old["audio_duration"] or prev_max or 0.0)
                    if old_measured > 0 and measured < old_measured * 0.90:
                        raise ValidationError(
                            "Shorter partial transcript rejected in favor of fuller existing recording. "
                            "Use force to replace it.",
                            reason="previous_transcript_kept", coverage=coverage,
                            quality=quality, stage="store",
                        )
            self._upsert_video(conn, video, source, language)
            conn.execute("DELETE FROM media_cache WHERE video_key=?", (video.key,))
            if media_signature and segments:
                conn.execute("INSERT INTO media_cache VALUES (?,?,?)",
                             (video.key, media_signature, len(segments)))
            conn.execute("DELETE FROM summaries WHERE video_key=?", (video.key,))
            if video.collection_id:
                conn.execute("DELETE FROM summaries WHERE video_key=? AND level LIKE 'batch:%'",
                             (video.collection_id,))
            if self.fts_enabled:
                conn.execute(
                    "DELETE FROM segments_fts WHERE rowid IN "
                    "(SELECT id FROM segments WHERE video_key=?)", (video.key,),
                )
            conn.execute("DELETE FROM segments WHERE video_key=?", (video.key,))
            conn.executemany(
                "INSERT INTO segments(video_key,start,end,text,speaker) VALUES (?,?,?,?,?)",
                ((video.key, seg.start, seg.end, seg.text, seg.speaker) for seg in segments),
            )
            if self.fts_enabled:
                conn.execute(
                    "INSERT INTO segments_fts(rowid,text,video_key,start) "
                    "SELECT id,text,video_key,start FROM segments WHERE video_key=?", (video.key,),
                )
            conn.execute(
                """UPDATE videos SET duration=?, coverage=?, quality=?, audio_duration=?, transcript_end=?
                   WHERE key=?""",
                (expected or end, coverage, quality, audio_duration, end, video.key),
            )
        return len(segments)

    def cached_media(self, key: str, signature: str) -> dict | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT title, language, duration, segment_count, quality, coverage, "
                "audio_duration, transcript_end, local_path, ingest_method FROM videos "
                "JOIN media_cache ON videos.key=media_cache.video_key WHERE key=? AND signature=?",
                (key, signature),
            ).fetchone()
        return dict(row) if row else None

    def update_local_path(self, key: str, local_path: str) -> None:
        if not local_path:
            return
        with self._connect() as conn:
            conn.execute("UPDATE videos SET local_path=?, updated_at=? WHERE key=?", (local_path, _now(), key))

    def get_segments(self, key: str, limit: int = -1, offset: int = 0, *,
                     start_seconds: float = 0, end_seconds: float | None = None) -> list[Segment]:
        sql = "SELECT start,end,text,speaker FROM segments WHERE video_key=?"
        params = [key]
        if start_seconds:
            sql += " AND end>?"
            params.append(start_seconds)
        if end_seconds is not None:
            sql += " AND start<?"
            params.append(end_seconds)
        with self._connect() as conn:
            rows = conn.execute(sql + " ORDER BY start,id LIMIT ? OFFSET ?", [*params, limit, offset]).fetchall()
        return [Segment(r["start"], r["end"], r["text"], r["speaker"]) for r in rows]

    def export_segments(self, videos: list[dict]) -> Iterator[tuple[dict, list[Segment]]]:
        # One connection per export, with only one transcript materialized at a time.
        with self._connect() as conn:
            for video in videos:
                rows = conn.execute("SELECT start,end,text,speaker FROM segments "
                                    "WHERE video_key=? ORDER BY start,id", (video["key"],))
                yield video, [Segment(*row) for row in rows]

    def export_videos(self, collection_id: str | None, author: str | None) -> list[dict]:
        if collection_id:
            sql = """SELECT * FROM videos WHERE collection_id=? OR key IN
                     (SELECT video_key FROM collection_items WHERE collection_id=?) ORDER BY page,key"""
            params = (collection_id, collection_id)
        else:
            sql = "SELECT * FROM videos WHERE author=? ORDER BY published_at DESC,key"
            params = (author,)
        with self._connect() as conn:
            return [dict(row) for row in conn.execute(sql, params)]

    def has_transcript(self, key: str) -> bool:
        with self._connect() as conn:
            row = conn.execute("SELECT 1 FROM segments WHERE video_key=? LIMIT 1", (key,)).fetchone()
        return row is not None

    def has_complete_transcript(self, key: str) -> bool:
        """True only when a non-partial-recording transcript exists (unified across all ingest paths)."""
        with self._connect() as conn:
            row = conn.execute(
                f"""SELECT 1 FROM videos
                    WHERE key=?
                      AND {_COMPLETE_TRANSCRIPT_FILTER}
                      AND EXISTS (SELECT 1 FROM segments WHERE video_key=videos.key)
                    LIMIT 1""",
                (key,),
            ).fetchone()
        return row is not None

    def ingested_urls(self, urls: list[str]) -> dict[str, VideoRef]:
        """Stage-1 pre-parse dedup for canonical single-video URLs (Bilibili/Douyin/XHS/YouTube)."""
        key_to_urls: dict[str, list[str]] = {}
        for u in urls:
            ident = canonical_identity(u)
            if not ident:
                continue
            plat, vid, _ = ident
            key_to_urls.setdefault(f"{plat}:{vid}", []).append(u)
        if not key_to_urls:
            return {}
        keys = list(key_to_urls)
        marks = ",".join("?" for _ in keys)
        result: dict[str, VideoRef] = {}
        with self._connect() as conn:
            rows = conn.execute(
                f"""SELECT key,platform,video_id,title,url,duration,cid,author,published_at,local_path,ingest_method
                    FROM videos
                    WHERE key IN ({marks})
                    AND {_COMPLETE_TRANSCRIPT_FILTER}
                    AND EXISTS (SELECT 1 FROM segments WHERE video_key=videos.key)""",
                keys,
            ).fetchall()
            for row in rows:
                ref = VideoRef(
                    row["platform"], row["video_id"], row["url"], row["title"],
                    row["duration"], row["cid"], author=row["author"] or "",
                    published_at=row["published_at"] or "",
                    local_path=row["local_path"] or "",
                    ingest_method=row["ingest_method"] or "",
                )
                for orig_url in key_to_urls.get(row["key"], ()):
                    result[orig_url] = ref
        return result

    def existing_keys(self, keys: list[str]) -> set[str]:
        """Return subset of keys that already have complete transcripts stored."""
        unique = [k for k in dict.fromkeys(keys) if k]
        if not unique:
            return set()
        found: set[str] = set()
        with self._connect() as conn:
            for i in range(0, len(unique), 200):
                batch = unique[i : i + 200]
                placeholders = ",".join("?" for _ in batch)
                rows = conn.execute(
                    f"""SELECT key FROM videos
                        WHERE key IN ({placeholders})
                          AND {_COMPLETE_TRANSCRIPT_FILTER}
                          AND EXISTS (SELECT 1 FROM segments WHERE video_key=videos.key)""",
                    batch,
                ).fetchall()
                found.update(row[0] for row in rows)
        return found

    def delete_video(self, key: str) -> bool:
        """Delete a video and all of its transcripts, FTS rows, summaries and cache."""
        with self._connect() as conn:
            exists = conn.execute("SELECT 1 FROM videos WHERE key=?", (key,)).fetchone()
            if not exists:
                return False
            if self.fts_enabled:
                conn.execute(
                    "DELETE FROM segments_fts WHERE rowid IN "
                    "(SELECT id FROM segments WHERE video_key=?)", (key,),
                )
            conn.execute("DELETE FROM summaries WHERE video_key=?", (key,))
            conn.execute("DELETE FROM collection_items WHERE video_key=?", (key,))
            conn.execute("DELETE FROM media_cache WHERE video_key=?", (key,))
            conn.execute("DELETE FROM segments WHERE video_key=?", (key,))
            conn.execute("DELETE FROM videos WHERE key=?", (key,))
        return True

    def sample_segments(self, limit: int = 25) -> list[dict]:
        """Evenly sample cues across all videos for collection-level questions."""
        limit = max(1, min(int(limit), 200))
        with self._connect() as conn:
            video_count = conn.execute("SELECT COUNT(DISTINCT video_key) FROM segments").fetchone()[0]
            if not video_count:
                return []
            per_video = max(1, limit // video_count)
            rows = conn.execute(
                """WITH ranked AS (
                       SELECT video_key, start, end, text,
                              ROW_NUMBER() OVER (PARTITION BY video_key ORDER BY start, id) AS rn
                       FROM segments
                   )
                   SELECT video_key, start, end, text FROM ranked
                   WHERE rn <= ? ORDER BY video_key, rn LIMIT ?""",
                (per_video, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def search(self, query: str, video_key: str | None = None, limit: int = 50,
               mode: str = "auto") -> list[dict]:
        if mode not in ("auto", "exact", "fuzzy"):
            raise ValidationError("mode must be auto, exact or fuzzy")
        query = (query or "").strip()
        if not query:
            return []
        limit = max(1, min(int(limit), 200))
        results: dict[tuple, dict] = {}

        def add(row: sqlite3.Row) -> None:
            item = dict(row)
            item["match_type"] = "exact" if query in item["text"] else "expanded"
            item.setdefault("snip", item["text"])
            results.setdefault((item["video_key"], item["start"], item["text"]), item)

        with self._connect() as conn:
            # Literal substring lookup first, including punctuation, % and _.
            exact_sql = "SELECT video_key,start,end,text FROM segments WHERE instr(text,?)>0"
            params = [query]
            if video_key:
                exact_sql += " AND video_key=?"
                params.append(video_key)
            if self.fts_enabled and self.fts_tokenizer == "trigram" and len(query) >= 3 and "\x00" not in query:
                exact_sql += " AND id IN (SELECT rowid FROM segments_fts WHERE segments_fts MATCH ?)"
                params.append('"' + query.replace('"', '""') + '"')
            for row in conn.execute(exact_sql + " LIMIT ?", [*params, limit]):
                add(row)
            expand = mode == "fuzzy" or (mode == "auto" and not results)
            if expand and self.fts_enabled and len(results) < limit:
                match_expr = _fts_match(query)
                if match_expr:
                    try:
                        sql = (
                            "SELECT s.video_key, s.start, s.end, s.text, "
                            "snippet(segments_fts,0,'','','…',12) AS snip "
                            "FROM segments_fts JOIN segments s ON s.id=segments_fts.rowid "
                            "WHERE segments_fts MATCH ?"
                        )
                        params: list = [match_expr]
                        if video_key:
                            sql += " AND s.video_key=?"
                            params.append(video_key)
                        for row in conn.execute(sql + " LIMIT ?", params + [limit]).fetchall():
                            add(row)
                    except sqlite3.OperationalError:
                        pass  # unexpected MATCH failure -> term expansion below
            terms = _search_terms(query) if expand else []
            for term in terms:
                if len(results) >= limit:
                    break
                sql = "SELECT video_key,start,end,text,text AS snip FROM segments WHERE text LIKE ? ESCAPE '!'"
                literal = term.replace("!", "!!").replace("%", "!%").replace("_", "!_")
                params = [f"%{literal}%"]
                if video_key:
                    sql += " AND video_key=?"
                    params.append(video_key)
                for row in conn.execute(sql + " LIMIT ?", params + [limit]).fetchall():
                    add(row)
        hits = sorted(
            results.values(),
            key=lambda h: (0 if query in h["text"] else 1, h["start"]),
        )[:limit]
        for hit in hits:
            hit["label"] = format_time(hit["start"])
        return hits

    # ---- jobs ---------------------------------------------------------------
    def set_job(
        self, job_id: str, video_key: str, stage: str, status: str, message: str = "",
        progress: dict | None = None, owner_pid: int | None = None,
    ) -> None:
        progress_json = json.dumps(progress, ensure_ascii=False) if progress is not None else None
        pid = os.getpid() if owner_pid is None else int(owner_pid)
        with self._connect() as conn:
            if progress_json is None:
                conn.execute(
                    """INSERT INTO jobs(id,video_key,stage,status,message,owner_pid,updated_at)
                       VALUES (?,?,?,?,?,?,?)
                       ON CONFLICT(id) DO UPDATE SET stage=excluded.stage, status=excluded.status,
                         message=excluded.message, owner_pid=excluded.owner_pid,
                         updated_at=excluded.updated_at""",
                    (job_id, video_key, stage, status, message, pid, _now()),
                )
            else:
                conn.execute(
                    """INSERT INTO jobs(id,video_key,stage,status,message,progress_json,owner_pid,updated_at)
                       VALUES (?,?,?,?,?,?,?,?)
                       ON CONFLICT(id) DO UPDATE SET stage=excluded.stage, status=excluded.status,
                         message=excluded.message, progress_json=excluded.progress_json,
                         owner_pid=excluded.owner_pid, updated_at=excluded.updated_at""",
                    (job_id, video_key, stage, status, message, progress_json, pid, _now()),
                )

    def get_job(self, job_id: str) -> dict:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        if row is None:
            raise NotFound("job not found", id=job_id)
        item = dict(row)
        raw = item.pop("progress_json", "") or ""
        if raw:
            try:
                item["progress"] = json.loads(raw)
            except json.JSONDecodeError:
                item["progress"] = None
        return item

    def get_job_or_none(self, job_id: str) -> dict | None:
        try:
            return self.get_job(job_id)
        except NotFound:
            return None

    def list_jobs(self, limit: int = 100) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM jobs ORDER BY updated_at DESC LIMIT ?", (max(1, min(limit, 500)),)).fetchall()
        return [dict(r) for r in rows]

    # ---- summaries ----------------------------------------------------------
    def save_summary(self, video_key: str, level: str, content: str, model: str = "") -> None:
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO summaries(video_key,level,content,model,updated_at) VALUES (?,?,?,?,?)
                   ON CONFLICT(video_key,level) DO UPDATE SET content=excluded.content,
                     model=excluded.model, updated_at=excluded.updated_at""",
                (video_key, level, content, model, _now()),
            )

    def get_summary(self, video_key: str, level: str) -> str | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT content FROM summaries WHERE video_key=? AND level=?", (video_key, level)
            ).fetchone()
        return row["content"] if row else None

    # ---- collections (subscription / incremental sync) ----------------------
    def register_collection(self, collection_id: str, platform: str, title: str, url: str, total: int) -> None:
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO collections(id,platform,title,url,total,last_sync) VALUES (?,?,?,?,?,?)
                   ON CONFLICT(id) DO UPDATE SET title=excluded.title, total=excluded.total,
                     last_sync=excluded.last_sync""",
                (collection_id, platform, title, url, total, _now()),
            )

    def new_items(self, collection_id: str, keys: list[str]) -> list[str]:
        """Return keys never seen before in this collection, then mark them as seen."""
        fresh: list[str] = []
        with self._connect() as conn:
            for key in keys:
                inserted = conn.execute(
                    "INSERT OR IGNORE INTO collection_items(collection_id,video_key) VALUES (?,?)",
                    (collection_id, key),
                )
                if inserted.rowcount:
                    fresh.append(key)
            conn.execute("UPDATE collections SET last_sync=? WHERE id=?", (_now(), collection_id))
        return fresh

    def forget_items(self, collection_id: str, keys: list[str]) -> None:
        """Un-mark failed items so the next sync retries them instead of skipping."""
        if not keys:
            return
        with self._connect() as conn:
            conn.executemany(
                "DELETE FROM collection_items WHERE collection_id=? AND video_key=?",
                [(collection_id, key) for key in keys],
            )

    def list_collections(self) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM collections ORDER BY last_sync DESC").fetchall()
        return [dict(r) for r in rows]

    def stats(self) -> dict:
        with self._connect() as conn:
            def count(table: str) -> int:
                return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            return {
                "videos": count("videos"),
                "segments": count("segments"),
                "jobs": count("jobs"),
                "collections": count("collections"),
                "summaries": count("summaries"),
                "fts5": self.fts_enabled,
                "fts_tokenizer": self.fts_tokenizer,
            }
