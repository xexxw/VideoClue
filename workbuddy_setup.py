"""Install the source checkout's Skill and stdio MCP entry for WorkBuddy and other MCP agents."""
from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SERVER = "videoclue"

CLIENT_PRESETS = {
    "workbuddy": {
        "config": Path.home() / ".workbuddy" / "mcp.json",
        "skills": Path.home() / ".workbuddy" / "skills",
        "format": "json",
        "hint": "Enable videoclue in WorkBuddy's Custom Connectors, then call get_status.",
    },
    "antigravity": {
        "config": Path.home() / ".gemini" / "antigravity" / "mcp_config.json",
        "skills": Path.home() / ".gemini" / "antigravity" / "skills",
        "format": "json",
        "hint": "Reload MCP servers in Antigravity, then call get_status.",
    },
    "claude-code": {
        "config": Path.home() / ".claude.json",
        "skills": Path.home() / ".claude" / "skills",
        "format": "json",
        "hint": "Restart Claude Code (or run the printed claude mcp add command), then call get_status.",
    },
    "codex": {
        "config": Path.home() / ".codex" / "config.toml",
        "skills": Path.home() / ".codex" / "skills",
        "format": "toml",
        "hint": "Paste the printed [mcp_servers.videoclue] block into ~/.codex/config.toml and restart Codex.",
    },
    "dsh": {
        "config": None,
        "skills": Path.home() / ".dsh" / "skills",
        "format": "json",
        "hint": "Import the printed mcpServers JSON in DSH (DeepSeek Harness) MCP settings, and mount the skill path.",
    },
    "generic": {
        "config": None,
        "skills": None,
        "format": "json",
        "hint": "Import the printed mcpServers JSON into your stdio MCP client.",
    },
}


def _codex_toml(entry: dict) -> str:
    args_toml = ", ".join(json.dumps(arg, ensure_ascii=False) for arg in entry["args"])
    env_lines = "\n".join(
        f'{k} = {json.dumps(v, ensure_ascii=False)}' for k, v in (entry.get("env") or {}).items()
    )
    block = (
        f"[mcp_servers.{SERVER}]\n"
        f'command = {json.dumps(entry["command"], ensure_ascii=False)}\n'
        f"args = [{args_toml}]\n"
    )
    if env_lines:
        block += f"\n[mcp_servers.{SERVER}.env]\n{env_lines}\n"
    return block


def _sync_skill(skills: Path, update: bool) -> Path:
    src = ROOT / "skills" / SERVER
    dst = skills / SERVER
    if dst.exists() and not update:
        if any(not (dst / path.relative_to(src)).is_file()
               or path.read_text(encoding="utf-8") != (dst / path.relative_to(src)).read_text(encoding="utf-8")
               for path in src.rglob("*.md")):
            raise ValueError("an older or modified videoclue skill exists; review it and use --update")
    for path in src.rglob("*.md"):
        target = dst / path.relative_to(src)
        target.parent.mkdir(parents=True, exist_ok=True)
        content = path.read_text(encoding="utf-8")
        if not target.exists() or target.read_text(encoding="utf-8") != content:
            atomic_write(target, content)
    return dst


def atomic_write(path: Path, text: str) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".videoclue-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(text)
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def install(config: Path, skills: Path, entry: dict, update: bool,
            hint: str = "Enable videoclue in WorkBuddy's Custom Connectors, then call get_status.") -> None:
    data = json.loads(config.read_text(encoding="utf-8-sig")) if config.exists() else {}
    if not isinstance(data, dict) or not isinstance(data.get("mcpServers", {}), dict):
        raise ValueError("mcp.json must contain an object with an optional mcpServers object")
    servers = data.setdefault("mcpServers", {})
    existing = servers.get(SERVER, {})
    if not isinstance(existing, dict) or not isinstance(existing.get("env", {}), dict):
        raise ValueError("existing VideoClue connector config must be repaired in client config")
    entry = {**existing, **entry, "env": {**entry["env"], **existing.get("env", {})}}
    if SERVER in servers and servers[SERVER] != entry and not update:
        raise ValueError("videoclue already exists; review its settings and use --update or --print-config")
    dst = _sync_skill(skills, update)
    if servers.get(SERVER) != entry:
        servers[SERVER] = entry
        config.parent.mkdir(parents=True, exist_ok=True)
        if config.is_file():
            fd, name = tempfile.mkstemp(dir=config.parent, prefix=config.name + ".", suffix=".bak")
            os.close(fd)
            shutil.copyfile(config, name)
            print(f"Backed up existing config to {name}")
        atomic_write(config, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    print(f"Connector: {config}\nSkill: {dst}")
    print(hint)


def main() -> int:
    if sys.version_info < (3, 10):
        print("VideoClue requires Python 3.10 or newer.", file=sys.stderr)
        return 1
    parser = argparse.ArgumentParser(description="Register VideoClue MCP connector and Skill for AI agents.")
    parser.add_argument("--client", choices=sorted(CLIENT_PRESETS), default="workbuddy",
                        help="target AI agent client (default: workbuddy)")
    parser.add_argument("--config", type=Path, default=None, help="override MCP config path")
    parser.add_argument("--skills", type=Path, default=None, help="override skills directory")
    parser.add_argument("--print-config", action="store_true", help="print client MCP config without writing")
    parser.add_argument("--update", action="store_true", help="migrate or refresh a VideoClue launcher and Skill")
    args = parser.parse_args()
    preset = CLIENT_PRESETS[args.client]
    config_path = args.config or preset["config"]
    skills_path = args.skills or preset["skills"]
    llm_mode = "workbuddy" if args.client == "workbuddy" else "agent"
    entry = {"type": "stdio", "command": sys.executable,
             "args": [str(ROOT / "workbuddy_launch.py")], "env": {"VS_LLM_MODE": llm_mode}}
    if args.print_config or args.client in {"generic", "dsh"}:
        if preset["format"] == "toml":
            print(_codex_toml(entry))
        else:
            print(json.dumps({"mcpServers": {SERVER: entry}}, ensure_ascii=True, indent=2))
            if args.client == "claude-code":
                cmd = " ".join(shlex.quote(p) for p in [
                    "claude", "mcp", "add", SERVER, "-e", f"VS_LLM_MODE={llm_mode}",
                    "--", entry["command"], *entry["args"],
                ])
                print(f"\n# Or register via Claude Code CLI:\n# {cmd}")
            elif args.client == "dsh":
                print(f"\n# DSH (DeepSeek Harness) Skill directory:\n# {ROOT / 'skills' / SERVER}")
                print(f"# {preset['hint']}")
        return 0
    if preset["format"] == "toml":
        try:
            dst = _sync_skill(skills_path, args.update)
        except (OSError, ValueError) as exc:
            print(f"Installation stopped: {exc}", file=sys.stderr)
            return 1
        print(f"Skill: {dst}\n\n# Add to {config_path}:\n{_codex_toml(entry)}")
        print(preset["hint"])
        return 0
    try:
        install(config_path, skills_path, entry, args.update, hint=preset["hint"])
    except (OSError, ValueError) as exc:
        print(f"Installation stopped: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
