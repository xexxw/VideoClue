"""Worker script: run OpenAI Whisper on a local GPU, emit JSON segments on stdout.

Executed by a *different* Python interpreter (one that has torch/whisper
installed) as a subprocess. The parent videoseek process stays dependency-free.
All diagnostics go to stderr so stdout is always valid JSON.
"""
from __future__ import annotations

import argparse
import json
import os
import sys

# This script lives next to vs_core/http.py, which would shadow the stdlib
# `http` module once torch imports urllib.request. Remove our own directory
# from sys.path before importing anything heavy.
_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:] = [p for p in sys.path if os.path.abspath(p or ".") != _HERE]

# torch + whisper may both link OpenMP on Windows; ONE libiomp5md.dll is enough.
os.environ.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("audio")
    parser.add_argument("--model", default="medium")
    parser.add_argument("--device", default="cuda")
    parser.add_argument("--language", default="zh")
    parser.add_argument("--model-dir", default="")
    args = parser.parse_args()

    try:
        import whisper
    except ImportError as exc:
        print(json.dumps({"error": "whisper not installed in worker interpreter",
                          "detail": str(exc)}), flush=True)
        return

    try:
        if args.model_dir:
            os.environ["WHISPER_CACHE_DIR"] = args.model_dir
        model = whisper.load_model(
            args.model, device=args.device,
            download_root=args.model_dir or None,
        )
        result = model.transcribe(
            args.audio, language=None if args.language in ("auto", "") else args.language,
            fp16=args.device.startswith("cuda"), verbose=False,
        )
        segments = [
            {"start": float(s["start"]), "end": float(s["end"]),
             "text": str(s["text"]).strip()}
            for s in result.get("segments", [])
            if str(s.get("text", "")).strip()
        ]
        print(json.dumps({"language": result.get("language", ""),
                          "segments": segments}, ensure_ascii=False), flush=True)
    except Exception as exc:  # surface worker failure to the parent as typed error
        print(json.dumps({"error": f"whisper inference failed: {exc}"}), flush=True)


if __name__ == "__main__":
    main()
