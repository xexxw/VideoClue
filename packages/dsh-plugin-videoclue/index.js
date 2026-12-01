/**
 * Thin Cordis / DeepSeek Harness (DSH) plugin wrapper for VideoClue.
 * Exposes the VideoClue stdio MCP server descriptor and skill metadata
 * without duplicating the Python core.
 */
import path from "node:path";

export const name = "dsh-plugin-videoclue";

export function buildMcpEntry(config = {}) {
  const pythonBin = config.pythonBin || (process.platform === "win32" ? "py" : "python3");
  const llmMode = config.llmMode || "agent";
  const repoDir = (config.videoClueDir || "").trim();

  const args = repoDir
    ? [path.join(repoDir, "workbuddy_launch.py")]
    : ["-m", "vs_core", "mcp"];

  return {
    type: "stdio",
    command: pythonBin,
    args,
    env: {
      VS_LLM_MODE: llmMode,
    },
  };
}

export function apply(ctx, config = {}) {
  const mcpEntry = buildMcpEntry(config);
  const meta = {
    id: "videoclue",
    title: "VideoClue · 声迹",
    repository: "https://github.com/xexxw/VideoClue",
    mcp: mcpEntry,
  };

  if (ctx && typeof ctx.emit === "function") {
    ctx.emit("videoclue/ready", meta);
  }
  return meta;
}

export default { name, buildMcpEntry, apply };
