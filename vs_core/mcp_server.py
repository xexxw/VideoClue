"""stdio MCP server (JSON-RPC 2.0) so WorkBuddy / Claude Code can call the pipeline."""
from __future__ import annotations

import json
import sys

from . import __version__
from .asr_profiles import profile_report
from .errors import NotFound, VideoSeekError
from .pipeline import VideoSeekService

# Handshake-era revisions this implementation can speak. Unknown client versions
# get the newest one as a counter-offer instead of a hard-coded stale reply.
SUPPORTED_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18")
LATEST_VERSION = "2025-06-18"

TOOLS = [
    {
        "name": "import_video",
        "description": "Parse a Bilibili/YouTube video or collection link; extract subtitles (ASR fallback), store with timestamps.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "video / playlist / collection URL"},
                "force": {"type": "boolean", "description": "reprocess already ingested videos"},
                "summarize": {"type": "boolean", "description": "also generate per-video summaries"},
            },
            "required": ["url"],
        },
    },
    {
        "name": "import_local_file",
        "description": "Ingest a local SRT/VTT/JSON/TXT subtitle file for offline processing.",
        "inputSchema": {
            "type": "object",
            "properties": {"path": {"type": "string"}, "title": {"type": "string"}},
            "required": ["path"],
        },
    },
    {
        "name": "get_subtitles",
        "description": "Return timestamped subtitle groups for a video key.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "key": {"type": "string"},
                "group_size": {"type": "integer", "default": 5},
                "offset": {"type": "integer", "minimum": 0, "default": 0},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 100},
            },
            "required": ["key"],
        },
    },
    {
        "name": "search_subtitles",
        "description": "Full-text search across transcripts; returns cues with timestamps.",
        "inputSchema": {
            "type": "object",
            "properties": {"query": {"type": "string"}, "key": {"type": "string"}, "limit": {"type": "integer", "default": 30}},
            "required": ["query"],
        },
    },
    {
        "name": "summarize_video",
        "description": "Generate (or return cached) a timestamp-preserving summary.",
        "inputSchema": {
            "type": "object",
            "properties": {"key": {"type": "string"}, "level": {"type": "string", "enum": ["brief", "balanced", "detailed"]}},
            "required": ["key"],
        },
    },
    {
        "name": "batch_summarize",
        "description": "Aggregate all summaries of a collection into one digest.",
        "inputSchema": {
            "type": "object",
            "properties": {"collection_id": {"type": "string"}, "level": {"type": "string"}},
            "required": ["collection_id"],
        },
    },
    {
        "name": "ask_video",
        "description": "Answer a question grounded in transcript chunks, with [MM:SS] citations.",
        "inputSchema": {
            "type": "object",
            "properties": {"question": {"type": "string"}, "key": {"type": "string"}},
            "required": ["question"],
        },
    },
    {"name": "list_videos", "description": "List ingested videos, optionally filtered by collection.",
     "inputSchema": {"type": "object", "properties": {"collection_id": {"type": "string"}}}},
    {"name": "list_collections", "description": "List subscribed collections.", "inputSchema": {"type": "object", "properties": {}}},
    {"name": "get_status", "description": "Report capabilities and database stats.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "llm_pending_requests",
     "description": "In workbuddy LLM mode: list LLM requests waiting for the WorkBuddy agent to answer.",
     "inputSchema": {"type": "object", "properties": {
         "limit": {"type": "integer", "default": 10},
         "job_id": {"type": "string", "description": "only return requests for this background job"}}}},
    {"name": "llm_reply",
     "description": "In workbuddy LLM mode: return the generated answer for a pending request id.",
     "inputSchema": {"type": "object", "properties": {
         "id": {"type": "string"}, "content": {"type": "string"}, "error": {"type": "string"}},
         "required": ["id"]}},
]


def _tool(name: str, description: str, properties: dict, required: list[str]) -> dict:
    return {"name": name, "description": description, "inputSchema": {
        "type": "object", "properties": properties, "required": required,
    }}


_STRING = {"type": "string"}
TOOLS.extend([
    _tool("get_asr_profiles", "Detect this machine and return shipped ASR presets. "
          "For a latest-model recommendation, use WorkBuddy web search with the returned research sources.",
          {}, []),
    _tool("start_import_video", "Start a long video/collection import; poll get_job for the result.",
          {**TOOLS[0]["inputSchema"]["properties"]}, ["url"]),
    _tool("start_transcribe", "Transcribe a local audio/video file; poll get_job for timestamps and its key.",
          {"path": _STRING, "title": _STRING, "language": _STRING, "force": {"type": "boolean"}}, ["path"]),
    _tool("start_analysis", "Start a summary, collection digest, or answer. In WorkBuddy mode, answer "
          "llm_pending_requests via llm_reply, then poll get_job; repeat for multi-part summaries.",
          {"kind": {"type": "string", "enum": ["summary", "batch", "ask"]}, "key": _STRING,
           "collection_id": _STRING, "level": _STRING, "question": _STRING,
           "force": {"type": "boolean"}}, ["kind"]),
    _tool("get_job", "Poll a background job started by this connector.",
          {"job_id": _STRING}, ["job_id"]),
])


def _call(name: str, args: dict, service: VideoSeekService):
    if name == "start_import_video":
        job = service.process_url_async(args["url"], args.get("force", False), args.get("summarize", False))
        return {"job_id": job}
    if name == "start_transcribe":
        path = args["path"]
        return {"job_id": service.start_job(path, lambda: service.import_media(
            path, args.get("title", ""), args.get("language", "auto"), args.get("force", False)
        ))}
    if name == "start_analysis":
        kind = args["kind"]
        level = args.get("level", "balanced")
        force = args.get("force", False)
        if kind == "summary":
            key = args["key"]
            job = service.start_job(key, lambda: service.summarize(key, level, force))
        elif kind == "batch":
            collection = args["collection_id"]
            job = service.start_job(collection, lambda: service.batch_summary(collection, level, force))
        elif kind == "ask":
            question = args["question"]
            job = service.start_job(args.get("key") or "question",
                                    lambda: service.ask(question, args.get("key")))
        else:
            raise ValueError("kind must be summary, batch, or ask")
        return {"job_id": job}
    if name == "get_job":
        result = service.get_job_result(args["job_id"])
        if result is None:
            raise NotFound("job unavailable in this connector session", id=args["job_id"])
        return result
    if service.settings.llm_mode == "workbuddy" and (
        name in {"summarize_video", "batch_summarize", "ask_video"}
        or (name == "import_video" and args.get("summarize"))
    ):
        raise ValueError("WorkBuddy mode requires start_analysis or start_import_video, then llm_reply and get_job")
    if name == "import_video":
        return service.process_url(args["url"], args.get("force", False), args.get("summarize", False), "balanced")
    if name == "import_local_file":
        return service.import_file(args["path"], args.get("title", ""))
    if name == "get_subtitles":
        return service.subtitles(args["key"], int(args.get("group_size", 5)),
                                 int(args.get("limit", 100)), int(args.get("offset", 0)))
    if name == "search_subtitles":
        return {"hits": service.search(args["query"], args.get("key"), int(args.get("limit", 30)))}
    if name == "summarize_video":
        return service.summarize(args["key"], args.get("level", "balanced"))
    if name == "batch_summarize":
        return service.batch_summary(args["collection_id"], args.get("level", "balanced"))
    if name == "ask_video":
        return service.ask(args["question"], args.get("key"))
    if name == "list_videos":
        return {"videos": service.videos(args.get("collection_id"))}
    if name == "list_collections":
        return {"collections": service.collections()}
    if name == "get_asr_profiles":
        return profile_report(service.settings.asr_profile)
    if name == "get_status":
        return {"capabilities": service.capabilities(), "stats": service.stats()}
    if name == "llm_pending_requests":
        return {"requests": service.llm.pending_requests(int(args.get("limit", 10)), args.get("job_id"))}
    if name == "llm_reply":
        job_id = str(args["id"])
        if not job_id:
            raise ValueError("id is required")
        count = service.llm.reply(job_id, str(args.get("content", "")), str(args.get("error", "")))
        return {"id": job_id, "replied": count}
    raise ValueError(f"unknown tool: {name}")


def _emit(payload: dict) -> None:
    print(json.dumps(payload, ensure_ascii=False), flush=True)


def _error(request_id, code: int, message: str) -> None:
    if request_id is not None:
        _emit({"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}})


def main() -> None:
    sys.stdin.reconfigure(encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8")
    service = VideoSeekService()
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(request, dict):
            _error(None, -32600, "invalid request")
            continue
        method = str(request.get("method") or "")
        request_id = request.get("id")
        if method.startswith("notifications/") or method == "initialized":
            continue

        if method == "initialize":
            params = request.get("params") or {}
            requested = params.get("protocolVersion") if isinstance(params, dict) else None
            if not isinstance(requested, str) or not requested:
                _error(request_id, -32602, "initialize.params.protocolVersion must be a non-empty string")
                continue
            version = requested if requested in SUPPORTED_VERSIONS else LATEST_VERSION
            result = {
                "protocolVersion": version,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "videoclue", "title": "VideoClue · 声迹", "version": __version__},
            }
        elif method == "tools/list":
            result = {"tools": TOOLS}
        elif method == "resources/list":
            result = {"resources": []}
        elif method == "prompts/list":
            result = {"prompts": []}
        elif method == "tools/call":
            params = request.get("params") or {}
            if not isinstance(params, dict):
                _error(request_id, -32602, "tools/call params must be an object")
                continue
            args = params.get("arguments") or {}
            if not isinstance(args, dict):
                _error(request_id, -32602, "tools/call params.arguments must be an object")
                continue
            name = str(params.get("name", ""))
            try:
                payload = _call(name, args, service)
                result = {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}]}
            except (VideoSeekError, ValueError, KeyError, TypeError) as exc:
                detail = exc.as_dict() if isinstance(exc, VideoSeekError) else {
                    "code": "invalid_arguments", "message": str(exc),
                }
                result = {"content": [{"type": "text", "text": json.dumps(detail, ensure_ascii=False)}],
                          "isError": True}
            except Exception as exc:  # never let one bad call kill the stdio loop
                result = {"content": [{"type": "text", "text": f"unexpected error: {exc}"}], "isError": True}
        elif method == "ping":
            result = {}
        else:
            _error(request_id, -32601, "method not found")
            continue
        if request_id is not None:
            _emit({"jsonrpc": "2.0", "id": request_id, "result": result})


if __name__ == "__main__":
    main()
