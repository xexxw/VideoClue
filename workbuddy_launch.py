"""Absolute-path MCP launcher for GUI clients with a restricted PATH and unknown cwd."""
import os
import sys
from pathlib import Path

from vs_core.mcp_server import main

if __name__ == "__main__":
    os.chdir(Path(__file__).resolve().parent)
    try:
        main()
    except Exception as exc:
        print(f"VideoClue MCP could not start: {exc}", file=sys.stderr)
        sys.exit(1)
