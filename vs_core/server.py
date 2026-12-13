"""Zero-dependency HTTP API + SSE progress stream (stdlib http.server)."""
from __future__ import annotations

import hashlib
import json
import logging
import mimetypes
import os
import secrets
import shutil
import signal
import sys
import tempfile
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from queue import Empty, Full, Queue
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from . import __version__
from .config import Settings, load_settings
from .errors import AuthRequired, NotFound, RateLimited, VideoSeekError, ValidationError
from .pipeline import MEDIA_SUFFIXES, VideoSeekService

MAX_BODY = 1024 * 1024
DEFAULT_MAX_UPLOAD_MB = 512
_UPLOAD_SLOTS = threading.BoundedSemaphore(2)
_MIME_TO_EXT = {
    "audio/webm": ".webm",
    "video/webm": ".webm",
    "audio/mp4": ".m4a",
    "video/mp4": ".mp4",
    "audio/mpeg": ".mp3",
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
    "audio/ogg": ".ogg",
    "audio/opus": ".opus",
    "audio/aac": ".aac",
    "video/quicktime": ".mov",
    "video/x-matroska": ".mkv",
}
logger = logging.getLogger("videoclue")


class PairingRegistry:
    """User-approved per-client token registry for browser extensions (stored 0600)."""

    def __init__(self, data_dir: Path) -> None:
        self.path = data_dir / "extension_clients.json"
        self._lock = threading.Lock()
        self._pending: dict[str, dict[str, Any]] = {}

    def _load(self) -> dict[str, dict[str, Any]]:
        if not self.path.is_file():
            return {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    def _save(self, clients: dict[str, dict[str, Any]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps(clients, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        if os.name != "nt":
            os.chmod(tmp, 0o600)
        tmp.replace(self.path)

    def _prune(self) -> None:
        now = time.time()
        expired = [cid for cid, entry in self._pending.items() if entry["expires_at"] <= now]
        for cid in expired:
            self._pending.pop(cid, None)

    def request_pairing(self, client_name: str, origin: str = "") -> dict[str, Any]:
        with self._lock:
            self._prune()
            if len(self._pending) >= 16:
                raise RateLimited("too many pending pairing requests; approve or wait for expiry")
            challenge_id = secrets.token_hex(12)
            code = f"{secrets.randbelow(1_000_000):06d}"
            self._pending[challenge_id] = {
                "challenge_id": challenge_id,
                "code": code,
                "client_name": (client_name or "Browser Extension")[:80],
                "origin": origin[:120],
                "expires_at": time.time() + 180,
                "approved": False,
                "client_id": None,
                "token": None,
            }
            return {
                "challenge_id": challenge_id,
                "code": code,
                "expires_in": 180,
                "expires_in_seconds": 180,
                "message": f"请在本机 VideoClue 网页端批准配对码 {code}。",
            }

    def approve(self, code: str) -> dict[str, Any]:
        clean = (code or "").strip()
        if not clean:
            raise ValidationError("pairing code is required")
        with self._lock:
            self._prune()
            match = next((e for e in self._pending.values() if secrets.compare_digest(e["code"], clean)), None)
            if not match:
                raise NotFound("pairing code not found or expired")
            if match["approved"]:
                return {"approved": True, "client_id": match["client_id"], "client_name": match["client_name"]}
            client_id = f"ext-{secrets.token_hex(6)}"
            token = secrets.token_urlsafe(24)
            clients = self._load()
            clients[client_id] = {
                "name": match["client_name"],
                "origin": match["origin"],
                "token_sha256": hashlib.sha256(token.encode("utf-8")).hexdigest(),
                "created_at": int(time.time()),
            }
            self._save(clients)
            match["approved"] = True
            match["client_id"] = client_id
            match["token"] = token
            return {"approved": True, "client_id": client_id, "client_name": match["client_name"]}

    def claim(self, challenge_id: str) -> dict[str, Any]:
        cid = (challenge_id or "").strip()
        if not cid:
            raise ValidationError("challenge_id is required")
        with self._lock:
            self._prune()
            entry = self._pending.get(cid)
            if not entry:
                return {"status": "expired"}
            if not entry["approved"]:
                return {"status": "pending"}
            token = entry["token"]
            client_id = entry["client_id"]
            self._pending.pop(cid, None)
            return {"status": "approved", "client_id": client_id, "token": token}

    def verify(self, token: str) -> str | None:
        raw = (token or "").strip()
        if len(raw) < 16:
            return None
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
        with self._lock:
            clients = self._load()
            for client_id, info in clients.items():
                if secrets.compare_digest(str(info.get("token_sha256") or ""), digest):
                    return client_id
        return None

    def revoke(self, client_id: str | None = None) -> int:
        with self._lock:
            clients = self._load()
            if client_id:
                if client_id in clients:
                    del clients[client_id]
                    self._save(clients)
                    return 1
                return 0
            count = len(clients)
            self._save({})
            return count

    def list_clients(self) -> list[dict[str, Any]]:
        with self._lock:
            clients = self._load()
            return [
                {"client_id": cid, "name": info.get("name", ""), "created_at": info.get("created_at", 0)}
                for cid, info in clients.items()
            ]

    def list_pending(self) -> list[dict[str, Any]]:
        with self._lock:
            self._prune()
            return [
                {"code": e["code"], "client_name": e["client_name"], "expires_in": max(0, int(e["expires_at"] - time.time()))}
                for e in self._pending.values()
                if not e["approved"]
            ]


def _validate_media_header(head: bytes, ext: str) -> bool:
    """Lightweight container magic-byte verification to reject HTML/text disguised as media."""
    if len(head) < 4:
        return False
    if ext == ".wav":
        return head[:4] == b"RIFF" and len(head) >= 12 and head[8:12] == b"WAVE"
    if ext in {".webm", ".mkv"}:
        return head[:4] == b"\x1a\x45\xdf\xa3"
    if ext in {".mp4", ".m4a", ".m4v", ".mov"}:
        return len(head) >= 8 and b"ftyp" in head[4:12]
    if ext in {".ogg", ".opus"}:
        return head[:4] == b"OggS"
    if ext == ".flac":
        return head[:4] == b"fLaC"
    if ext == ".mp3":
        return head[:3] == b"ID3" or (head[0] == 0xFF and (head[1] & 0xE0) == 0xE0)
    if ext == ".aac":
        return head[:4] == b"ADIF" or (head[0] == 0xFF and (head[1] & 0xF0) == 0xF0)
    return True


def _max_upload_bytes() -> int:
    raw = os.environ.get("VS_MAX_UPLOAD_MB", "").strip()
    try:
        mb = int(raw) if raw else DEFAULT_MAX_UPLOAD_MB
    except ValueError:
        mb = DEFAULT_MAX_UPLOAD_MB
    return max(1, min(mb, 2048)) * 1024 * 1024


def _log(level: str, message: str, request_id: str = "", **fields: Any) -> None:
    """Structured single-line JSON log; level is both a field and a log level."""
    payload = {"level": level, "msg": message, "request_id": request_id, **fields}
    line = json.dumps(payload, ensure_ascii=False)
    log = getattr(logger, level.lower(), None)
    (log or logger.info)(line)


class AppHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    service: VideoSeekService
    settings: Settings
    web_dir: Path
    sse_queues: list[Queue]
    sse_lock: threading.Lock
    pairing: PairingRegistry | None = None

    def _pairing_registry(self) -> PairingRegistry:
        cls = type(self)
        if cls.pairing is None:
            cls.pairing = PairingRegistry(self.settings.data_dir)
        return cls.pairing

    def _is_local_ui_origin(self, origin: str) -> bool:
        if not origin:
            return True
        return origin in {f"http://127.0.0.1:{self.settings.port}", f"http://localhost:{self.settings.port}"}

    def log_message(self, fmt: str, *args) -> None:
        _log("info", "http", path=fmt % args)

    # ---- response helpers --------------------------------------------------
    def _is_trusted_origin(self, origin: str) -> bool:
        if not origin:
            return True
        allowed = {f"http://127.0.0.1:{self.settings.port}", f"http://localhost:{self.settings.port}"}
        return origin in allowed or origin.startswith(("chrome-extension://", "moz-extension://"))

    def _headers(self, extra: dict | None = None) -> None:
        origin = self.headers.get("Origin", "")
        if origin and self._is_trusted_origin(origin):
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header(
                "Access-Control-Allow-Headers",
                "Content-Type, X-VideoClue-Token, X-Video-Url, X-Video-Title, "
                "X-Video-Author, X-Video-Platform, X-Ingest-Method, X-Media-Ext, "
                "X-Language, X-Force, X-Expected-Duration, X-Clip-Start",
            )
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Request-ID", self.request_id)
        for key, value in (extra or {}).items():
            self.send_header(key, value)

    def _send(self, status: int, body: bytes, content_type: str, extra: dict | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self._headers(extra)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, payload: Any, status: int = 200) -> None:
        self._send(status, json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                   "application/json; charset=utf-8")

    def _error(self, exc: Exception) -> None:
        if isinstance(exc, VideoSeekError):
            self._json({"error": exc.as_dict()}, exc.status)
            _log("warn", exc.message, self.request_id, code=exc.code)
        else:
            self._json({"error": {"code": "internal_error", "message": "unexpected server error"}}, 500)
            _log("error", "unhandled exception", self.request_id, detail=repr(exc))

    def _body(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError as exc:
            raise ValidationError("invalid Content-Length") from exc
        if length < 0:
            raise ValidationError("invalid Content-Length")
        if length == 0:
            return {}
        if length > MAX_BODY:
            raise ValidationError("request body too large", limit=MAX_BODY)
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValidationError("invalid JSON body") from exc
        if not isinstance(data, dict):
            raise ValidationError("JSON body must be an object")
        return data

    @staticmethod
    def _str(data: dict, key: str, required: bool = False, max_len: int = 2000) -> str:
        value = data.get(key)
        if value is None:
            if required:
                raise ValidationError(f"{key} is required")
            return ""
        if not isinstance(value, str):
            raise ValidationError(f"{key} must be a string")
        value = value.strip()
        if len(value) > max_len:
            raise ValidationError(f"{key} too long", limit=max_len)
        if required and not value:
            raise ValidationError(f"{key} is required")
        return value

    # ---- routing ------------------------------------------------------------
    def do_OPTIONS(self) -> None:
        self.request_id = uuid.uuid4().hex[:8]
        self._send(204, b"", "text/plain")

    def do_GET(self) -> None:
        self.request_id = uuid.uuid4().hex[:8]
        split = urlsplit(self.path)
        path, query = split.path, parse_qs(split.query)
        try:
            if path == "/health":
                return self._json({"status": "ok"})
            if path == "/ready":
                return self._json({"ready": True, "capabilities": self.service.capabilities()})
            if path == "/api/pairing/status":
                client_ip = (self.client_address[0] if self.client_address else "")
                origin = self.headers.get("Origin", "")
                if client_ip not in {"127.0.0.1", "::1"} or not self._is_trusted_origin(origin):
                    raise AuthRequired("pairing status is only available on local loopback")
                reg = self._pairing_registry()
                clients = reg.list_clients()
                resp_data: dict[str, Any] = {
                    "port": self.settings.port,
                    "max_upload_mb": _max_upload_bytes() // (1024 * 1024),
                    "paired_clients": len(clients),
                }
                # The Web UI polls only for approvals. Extension callers still
                # receive the current recognition engine and privacy indicator.
                if query.get("brief") != ["1"]:
                    eng = self.service.capabilities().get("asr_engine_available")
                    resp_data["asr_engine"] = eng
                    resp_data["asr_locality"] = "off" if not eng else ("cloud" if eng == "openai" else "local")
                if self._is_local_ui_origin(origin):
                    resp_data["pending"] = reg.list_pending()
                    resp_data["clients"] = clients
                return self._json(resp_data)
            if path == "/api/events":
                return self._events()
            if path == "/api/capabilities":
                return self._json(self.service.capabilities())
            if path == "/api/stats":
                return self._json(self.service.stats())
            if path == "/api/videos":
                return self._json({"videos": self.service.videos(query.get("collection_id", [None])[0])})
            if path == "/api/collections":
                return self._json({"collections": self.service.collections()})
            if path == "/api/jobs":
                return self._json({"jobs": self.service.jobs()})
            if path == "/api/job":
                job_id = (query.get("id") or [""])[0]
                if not job_id:
                    raise ValidationError("id is required")
                result = self.service.get_job_result(job_id)
                if result is None:
                    raise NotFound("async job not found", id=job_id)
                return self._json({
                    "job_id": job_id,
                    "status": result["status"],
                    "done": result["status"] != "PROCESSING",
                    "result": result["result"],
                    "error": result["error"],
                    "job": self.service.store.get_job(job_id),
                })
            def option(name, default=None):
                return (query.get(name) or [default])[0]

            if path == "/api/subtitles":
                key = (query.get("key") or [""])[0]
                if not key:
                    raise ValidationError("key is required")
                size = int((query.get("group") or ["5"])[0])
                return self._json(self.service.subtitles(key, size, start_seconds=option("start_seconds", 0),
                                                         end_seconds=option("end_seconds"), compact=option("compact") == "1"))
            if path == "/api/search":
                q = (query.get("q") or [""])[0]
                key = (query.get("key") or [None])[0]
                limit = int((query.get("limit") or ["50"])[0])
                return self._json({"hits": self.service.search(q, key, limit, mode=option("mode", "auto"),
                                                          context_seconds=option("context_seconds", 0),
                                                          compact=option("compact") == "1")})
            if path == "/api/export":
                key = option("key")
                fmt = option("fmt", "srt" if key else "md")
                if fmt not in {"srt", "txt", "md"}:
                    raise ValidationError("fmt must be srt, txt or md")
                text, mime = self.service.export(key, fmt, author=option("author"),
                                                 collection_id=option("collection_id"), keys=query.get("keys"))
                return self._send(
                    200, text.encode("utf-8"), mime,
                    {"Content-Disposition": f'attachment; filename="{fmt}-export.{fmt}"'},
                )
            return self._static(path)
        except (ValueError, TypeError) as exc:
            self._error(ValidationError("invalid query parameter", detail=str(exc)))
        except VideoSeekError as exc:
            self._error(exc)
        except Exception as exc:
            self._error(exc)

    def _handle_upload(self) -> None:
        client_ip = (self.client_address[0] if self.client_address else "")
        if client_ip not in {"127.0.0.1", "::1"}:
            raise AuthRequired("media upload is only allowed on local loopback")
        supplied = (self.headers.get("X-VideoClue-Token") or "").strip()
        if not self._pairing_registry().verify(supplied):
            raise AuthRequired("invalid or missing X-VideoClue-Token; complete user-approved pairing first")

        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError as exc:
            raise ValidationError("invalid Content-Length") from exc
        limit = _max_upload_bytes()
        if length <= 0:
            raise ValidationError("empty media upload")
        if length > limit:
            raise ValidationError("uploaded media exceeds size limit", limit_bytes=limit)

        raw_ext = (self.headers.get("X-Media-Ext") or "").strip().lower()
        if raw_ext and not raw_ext.startswith("."):
            raw_ext = "." + raw_ext
        ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        ext = raw_ext if raw_ext in MEDIA_SUFFIXES else _MIME_TO_EXT.get(ctype, "")
        if ext not in MEDIA_SUFFIXES:
            raise ValidationError("unsupported media type; send audio/webm, video/mp4, audio/mp4, etc.", content_type=ctype)

        def hdr(name: str, max_len: int = 1000) -> str:
            val = unquote((self.headers.get(name) or "").strip())
            return val[:max_len]

        def hdr_float(name: str) -> float:
            raw_v = hdr(name, 32)
            if not raw_v:
                return 0.0
            try:
                return max(0.0, float(raw_v))
            except ValueError:
                return 0.0

        source_url = hdr("X-Video-Url", 2000)
        title = hdr("X-Video-Title", 300)
        author = hdr("X-Video-Author", 120)
        platform = hdr("X-Video-Platform", 40)
        ingest_method = hdr("X-Ingest-Method", 32) or "browser_upload"
        language = hdr("X-Language", 16) or "auto"
        force = hdr("X-Force", 8).lower() in {"1", "true", "yes"}
        expected_duration = hdr_float("X-Expected-Duration")
        clip_start = hdr_float("X-Clip-Start")

        if not _UPLOAD_SLOTS.acquire(blocking=False):
            raise RateLimited("too many concurrent media uploads; wait for an active upload to finish")
        upload_dir = Path(tempfile.mkdtemp(prefix="videoclue-upload-"))
        media_file = upload_dir / f"upload{ext}"
        prev_timeout = self.connection.gettimeout()
        try:
            self.connection.settimeout(30.0)
            remaining = length
            head = b""
            with media_file.open("wb") as out:
                while remaining > 0:
                    try:
                        chunk = self.rfile.read(min(65536, remaining))
                    except (TimeoutError, OSError) as exc:
                        raise ValidationError("media upload timed out or connection dropped") from exc
                    if not chunk:
                        raise ValidationError("incomplete media upload stream")
                    if len(head) < 16:
                        head += chunk[: 16 - len(head)]
                    out.write(chunk)
                    remaining -= len(chunk)
            if not _validate_media_header(head, ext):
                raise ValidationError("uploaded content does not match declared media container", ext=ext)

            def run_upload() -> dict:
                try:
                    return self.service.import_media(
                        media_file,
                        title=title,
                        language=language,
                        force=force,
                        source_url=source_url,
                        author=author,
                        platform=platform,
                        ingest_method=ingest_method,
                        persist_local_path=False,
                        expected_duration=expected_duration,
                        clip_start=clip_start,
                    )
                finally:
                    shutil.rmtree(upload_dir, ignore_errors=True)

            label = title or platform or "browser-upload"
            job_id = self.service.start_job(label, run_upload)
            self._json({"job_id": job_id, "status": "PROCESSING", "bytes": length}, 202)
        except Exception:
            shutil.rmtree(upload_dir, ignore_errors=True)
            raise
        finally:
            try:
                self.connection.settimeout(prev_timeout)
            except OSError:
                pass
            _UPLOAD_SLOTS.release()

    def do_POST(self) -> None:
        self.request_id = uuid.uuid4().hex[:8]
        path = urlsplit(self.path).path
        try:
            if path == "/api/ingest/upload":
                return self._handle_upload()
            data = self._body()
            if path == "/api/pairing/request":
                client_ip = (self.client_address[0] if self.client_address else "")
                origin = self.headers.get("Origin", "")
                if client_ip not in {"127.0.0.1", "::1"} or not self._is_trusted_origin(origin):
                    raise AuthRequired("pairing request only allowed on local loopback")
                return self._json(
                    self._pairing_registry().request_pairing(self._str(data, "client_name") or "VideoClue Clipper", origin),
                    201,
                )
            if path == "/api/pairing/approve":
                client_ip = (self.client_address[0] if self.client_address else "")
                origin = self.headers.get("Origin", "")
                if client_ip not in {"127.0.0.1", "::1"} or not self._is_local_ui_origin(origin):
                    raise AuthRequired("pairing approval must come from the local VideoClue Web UI or CLI")
                return self._json(self._pairing_registry().approve(self._str(data, "code", required=True)))
            if path == "/api/pairing/claim":
                client_ip = (self.client_address[0] if self.client_address else "")
                origin = self.headers.get("Origin", "")
                if client_ip not in {"127.0.0.1", "::1"} or not self._is_trusted_origin(origin):
                    raise AuthRequired("pairing claim only allowed on local loopback")
                return self._json(self._pairing_registry().claim(self._str(data, "challenge_id", required=True)))
            if path == "/api/pairing/revoke":
                client_ip = (self.client_address[0] if self.client_address else "")
                origin = self.headers.get("Origin", "")
                if client_ip not in {"127.0.0.1", "::1"} or not self._is_local_ui_origin(origin):
                    raise AuthRequired("pairing revocation must come from the local VideoClue Web UI or CLI")
                revoked = self._pairing_registry().revoke(self._str(data, "client_id") or None)
                return self._json({"revoked": revoked})
            if path in ("/api/process", "/api/process/async"):
                url = self._str(data, "url", required=True)
                options = dict(
                    force=bool(data.get("force", False)),
                    summarize=bool(data.get("summarize", False)),
                    level=self._str(data, "level") or "balanced",
                )
                if path == "/api/process/async":
                    job_id = self.service.process_url_async(url, **options)
                    return self._json({"job_id": job_id, "status": "PROCESSING"}, 202)
                return self._json(self.service.process_url(url, **options))
            if path == "/api/import":
                return self._json(self.service.import_file(
                    self._str(data, "path", required=True), self._str(data, "title")
                ))
            if path == "/api/transcribe/async":
                media_path = self._str(data, "path", required=True)
                title = self._str(data, "title")
                language = self._str(data, "language") or "auto"
                force = bool(data.get("force", False))
                source_url = self._str(data, "source_url")
                author = self._str(data, "author")
                platform = self._str(data, "platform")
                ingest_method = self._str(data, "ingest_method") or "file"
                job_id = self.service.start_job(
                    title or media_path,
                    lambda: self.service.import_media(
                        media_path, title, language, force,
                        source_url=source_url, author=author, platform=platform,
                        ingest_method=ingest_method,
                    ),
                )
                return self._json({"job_id": job_id, "status": "PROCESSING"}, 202)
            if path == "/api/discover":
                return self._json(self.service.discover(
                    self._str(data, "url", required=True),
                    int(data.get("limit", 30)),
                    self._str(data, "since") or None,
                    data.get("min_duration"),
                    data.get("max_duration"),
                ))
            if path == "/api/batch":
                urls = data.get("urls")
                if not isinstance(urls, list):
                    raise ValidationError("urls must be a list")
                job_id = self.service.process_batch_async(
                    urls,
                    collection_title=self._str(data, "collection_title"),
                    force=bool(data.get("force", False)),
                    subtitle_only=bool(data.get("subtitle_only", False)),
                    summarize=bool(data.get("summarize", False)),
                    level=self._str(data, "level") or "balanced",
                )
                return self._json({"job_id": job_id, "status": "PROCESSING"}, 202)
            if path == "/api/job/cancel":
                return self._json(self.service.cancel_job(self._str(data, "job_id", required=True)))
            if path == "/api/summary":
                return self._json(self.service.summarize(
                    self._str(data, "key", required=True),
                    self._str(data, "level") or "balanced",
                    bool(data.get("force", False)),
                ))
            if path == "/api/batch-summary":
                return self._json(self.service.batch_summary(
                    self._str(data, "collection_id", required=True),
                    self._str(data, "level") or "balanced",
                    bool(data.get("force", False)),
                ))
            if path == "/api/ask":
                return self._json(self.service.ask(
                    self._str(data, "question", required=True),
                    self._str(data, "key") or None,
                    int(data.get("limit", 25)),
                ))
            self._json({"error": {"code": "not_found", "message": "unknown endpoint"}}, 404)
        except VideoSeekError as exc:
            self._error(exc)
        except (ValueError, TypeError) as exc:
            self._error(ValidationError("invalid parameter", detail=str(exc)))
        except Exception as exc:
            self._error(exc)

    # ---- static + SSE --------------------------------------------------------
    def _static(self, path: str) -> None:
        rel = "index.html" if path in ("/", "") else path.lstrip("/")
        target = (self.web_dir / rel).resolve()
        if not target.is_relative_to(self.web_dir.resolve()) or not target.is_file():
            self._json({"error": {"code": "not_found", "message": "asset not found"}}, 404)
            return
        mime = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        if target.suffix in (".html", ".js", ".css"):
            mime += "; charset=utf-8"
        self._send(200, target.read_bytes(), mime, {"Cache-Control": "no-store"})

    def _events(self) -> None:
        queue: Queue = Queue(maxsize=200)
        with self.sse_lock:
            self.sse_queues.append(queue)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        self._headers()
        self.end_headers()
        try:
            self.wfile.write(b": connected\n\n")
            self.wfile.flush()
            while True:
                try:
                    event = queue.get(timeout=15)
                except Empty:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
                    continue
                self.wfile.write(("data: " + json.dumps(event, ensure_ascii=False) + "\n\n").encode("utf-8"))
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            with self.sse_lock:
                if queue in self.sse_queues:
                    self.sse_queues.remove(queue)


def create_server(settings: Settings | None = None) -> ThreadingHTTPServer:
    settings = settings or load_settings()
    service = VideoSeekService(settings)
    queues: list[Queue] = []
    lock = threading.Lock()

    def broadcast(event: dict) -> None:
        with lock:
            for queue in list(queues):
                try:
                    queue.put_nowait(event)
                except Full:
                    try:  # a stalled client must not accumulate events forever
                        queue.get_nowait()
                        queue.put_nowait(event)
                    except (Empty, Full):
                        pass
                except Exception:
                    pass

    service.on_progress(broadcast)
    AppHandler.service = service
    AppHandler.settings = settings
    AppHandler.web_dir = Path(__file__).resolve().parent.parent / "web"
    AppHandler.sse_queues = queues
    AppHandler.sse_lock = lock
    server = ThreadingHTTPServer((settings.host, settings.port), AppHandler)
    server.daemon_threads = True

    def shutdown(*_args: Any) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, shutdown)
        except (ValueError, OSError):
            pass
    return server


def main() -> None:
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(message)s")
    settings = load_settings()
    for warning in settings.validate():
        _log("warn", warning)
    server = create_server(settings)
    print(
        f"\nVideoClue · 声迹 v{__version__}\n\n"
        f"  本机工作台    http://{settings.host}:{settings.port}\n"
        f"  浏览器扩展    首次连接请在网页顶部批准配对\n"
        f"  停止服务      Ctrl+C\n",
        file=sys.stderr,
        flush=True,
    )
    _log("info", "server started", host=settings.host, port=settings.port)
    try:
        server.serve_forever(poll_interval=0.3)
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
