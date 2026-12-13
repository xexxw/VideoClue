"""Zero-dependency HTTP API + SSE progress stream (stdlib http.server)."""
from __future__ import annotations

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
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from queue import Empty, Full, Queue
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from .config import Settings, load_settings
from .errors import AuthRequired, NotFound, VideoSeekError, ValidationError
from .pipeline import MEDIA_SUFFIXES, VideoSeekService

MAX_BODY = 1024 * 1024
DEFAULT_MAX_UPLOAD_MB = 512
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


def _pairing_token(settings: Settings) -> str:
    """Load or generate a local-only pairing token (0600) for browser extensions."""
    path = settings.data_dir / "extension_token"
    if path.is_file():
        token = path.read_text(encoding="utf-8").strip()
        if len(token) >= 16:
            return token
    path.parent.mkdir(parents=True, exist_ok=True)
    token = secrets.token_urlsafe(24)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(token + "\n", encoding="utf-8")
    if os.name != "nt":
        os.chmod(tmp, 0o600)
    tmp.replace(path)
    return token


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
                "X-Video-Author, X-Video-Platform, X-Ingest-Method, X-Media-Ext, X-Language, X-Force",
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
            if path == "/api/pairing":
                client_ip = (self.client_address[0] if self.client_address else "")
                origin = self.headers.get("Origin", "")
                if client_ip not in {"127.0.0.1", "::1"} or not self._is_trusted_origin(origin):
                    raise AuthRequired("pairing is only allowed from local loopback or trusted browser extension")
                return self._json({
                    "token": _pairing_token(self.settings),
                    "port": self.settings.port,
                    "max_upload_mb": _max_upload_bytes() // (1024 * 1024),
                })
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
        expected = _pairing_token(self.settings)
        if not supplied or not secrets.compare_digest(supplied, expected):
            raise AuthRequired("invalid or missing X-VideoClue-Token; pair with GET /api/pairing first")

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

        source_url = hdr("X-Video-Url", 2000)
        title = hdr("X-Video-Title", 300)
        author = hdr("X-Video-Author", 120)
        platform = hdr("X-Video-Platform", 40)
        ingest_method = hdr("X-Ingest-Method", 32) or "browser_upload"
        language = hdr("X-Language", 16) or "auto"
        force = hdr("X-Force", 8).lower() in {"1", "true", "yes"}

        upload_dir = Path(tempfile.mkdtemp(prefix="videoclue-upload-"))
        media_file = upload_dir / f"upload{ext}"
        try:
            remaining = length
            with media_file.open("wb") as out:
                while remaining > 0:
                    chunk = self.rfile.read(min(65536, remaining))
                    if not chunk:
                        raise ValidationError("incomplete media upload stream")
                    out.write(chunk)
                    remaining -= len(chunk)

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
                    )
                finally:
                    shutil.rmtree(upload_dir, ignore_errors=True)

            label = title or platform or "browser-upload"
            job_id = self.service.start_job(label, run_upload)
            self._json({"job_id": job_id, "status": "PROCESSING", "bytes": length}, 202)
        except Exception:
            shutil.rmtree(upload_dir, ignore_errors=True)
            raise

    def do_POST(self) -> None:
        self.request_id = uuid.uuid4().hex[:8]
        path = urlsplit(self.path).path
        try:
            if path == "/api/ingest/upload":
                return self._handle_upload()
            data = self._body()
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
    _log("info", "server started", host=settings.host, port=settings.port)
    try:
        server.serve_forever(poll_interval=0.3)
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
