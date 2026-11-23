"""Install the source checkout's Skill and stdio MCP entry for WorkBuddy."""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SERVER = "videoclue"
LEGACY_TITLES = {"videoseek": "# 声迹 · ShengJi", "cuetrellis": "# CueTrellis · 声迹"}


def atomic_write(path: Path, text: str) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".videoclue-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(text)
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def _owns_legacy_entry(entry: object) -> bool:
    if not isinstance(entry, dict):
        return False
    args = entry.get("args")
    if isinstance(args, list) and len(args) == 1 and isinstance(args[0], str):
        return Path(args[0]).expanduser().resolve() == ROOT / "workbuddy_launch.py"
    cwd = entry.get("cwd")
    return (args == ["-m", "vs_core", "mcp"] and isinstance(cwd, str)
            and Path(cwd).expanduser().resolve() == ROOT)


def _archive_legacy_skill(skills: Path, name: str) -> None:
    installed = skills / name
    manifest = installed / "SKILL.md"
    if installed.is_symlink() or not manifest.is_file():
        return
    header = manifest.read_text(encoding="utf-8").splitlines()
    if f"name: {name}" not in header or LEGACY_TITLES[name] not in header:
        return
    backups = skills.parent / "skill-backups"
    backups.mkdir(parents=True, exist_ok=True)
    archive = Path(tempfile.mkdtemp(dir=backups, prefix="videoclue-legacy-"))
    os.replace(installed, archive / name)
    print(f"Archived former VideoClue Skill to {archive}")



def install(config: Path, skills: Path, entry: dict, update: bool) -> None:
    data = json.loads(config.read_text(encoding="utf-8-sig")) if config.exists() else {}
    if not isinstance(data, dict) or not isinstance(data.get("mcpServers", {}), dict):
        raise ValueError("mcp.json must contain an object with an optional mcpServers object")
    servers = data.setdefault("mcpServers", {})
    src = ROOT / "skills" / SERVER
    dst = skills / SERVER
    legacy = {name: servers[name] for name in LEGACY_TITLES if _owns_legacy_entry(servers.get(name))}
    if legacy and not update:
        raise ValueError("an older connector from this checkout exists; use --update to migrate it")
    existing = servers.get(SERVER, {})
    preserved, env = {}, {}
    for candidate in [*legacy.values(), existing]:
        if not isinstance(candidate, dict) or not isinstance(candidate.get("env", {}), dict):
            raise ValueError("existing VideoClue connector config must be repaired in WorkBuddy")
        preserved.update(candidate)
        env.update(candidate.get("env", {}))
    entry = {**preserved, **entry, "env": {**entry["env"], **env}}
    if SERVER in servers and servers[SERVER] != entry and not update:
        raise ValueError("videoclue already exists; review its settings and use --update or --print-config")
    if dst.exists() and not update:
        if any(not (dst / path.relative_to(src)).is_file()
               or path.read_bytes() != (dst / path.relative_to(src)).read_bytes()
               for path in src.rglob("*.md")):
            raise ValueError("an older or modified videoclue skill exists; review it and use --update")
    if servers.get(SERVER) != entry or legacy:
        servers[SERVER] = entry
        for name in legacy:
            del servers[name]
        config.parent.mkdir(parents=True, exist_ok=True)
        if config.is_file():
            fd, name = tempfile.mkstemp(dir=config.parent, prefix=config.name + ".", suffix=".bak")
            os.close(fd)
            shutil.copyfile(config, name)
            print(f"Backed up existing config to {name}")
        atomic_write(config, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    for path in src.rglob("*.md"):
        target = dst / path.relative_to(src)
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.exists() or target.read_bytes() != path.read_bytes():
            atomic_write(target, path.read_text(encoding="utf-8"))
    for name in legacy:
        _archive_legacy_skill(skills, name)
    print(f"Connector: {config}\nSkill: {dst}")
    print("Enable videoclue in WorkBuddy's Custom Connectors, then call get_status.")


def main() -> int:
    if sys.version_info < (3, 10):
        print("VideoClue requires Python 3.10 or newer.", file=sys.stderr)
        return 1
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, default=Path.home() / ".workbuddy" / "mcp.json")
    parser.add_argument("--skills", type=Path, default=Path.home() / ".workbuddy" / "skills")
    parser.add_argument("--print-config", action="store_true", help="print JSON for WorkBuddy's editor")
    parser.add_argument("--update", action="store_true", help="migrate or refresh a VideoClue launcher and Skill")
    args = parser.parse_args()
    entry = {"type": "stdio", "command": sys.executable,
             "args": [str(ROOT / "workbuddy_launch.py")], "env": {"VS_LLM_MODE": "workbuddy"}}
    if args.print_config:
        print(json.dumps({"mcpServers": {SERVER: entry}}, ensure_ascii=True, indent=2))
        return 0
    try:
        install(args.config, args.skills, entry, args.update)
    except (OSError, ValueError) as exc:
        print(f"Installation stopped: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
