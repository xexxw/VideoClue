# Changelog

## 0.1.0

首个公开发布版本：

- 零第三方核心依赖的本地音视频转写与时间戳字幕检索库（SQLite + FTS5 `trigram` 中文倒排索引）。
- 支持本地音视频/字幕、B站（单视频/分P/合集/UP主空间）、YouTube（单视频/播放列表/频道）以及通用 `yt-dlp` 兜底链接。
- 默认三档本地 Qwen3-ASR 配置（Apple Silicon MLX、Windows x64 CPU ONNX、Windows NVIDIA CrispASR CUDA），附硬件探测、30 天基线自检与上游 Release 更新探测（`check_asr_updates`）。
- 完整 stdio MCP 服务与多 Agent 接入（WorkBuddy / Antigravity / Codex / Claude Code / 通用 MCP），支持 `VS_LLM_MODE=agent` 桥接复用宿主 Agent 模型额度。
- 支持 Agent 两阶段 UP 主/频道非标筛选与批量受控转写（`discover_videos` / `start_batch_import` / `cancel_job` / 自动归集）、可点击跳转原片的 Markdown 导出、以及 `capture_frame` 按需关键帧抽图。
- 内置零构建轻量 Web UI（支持本地音视频转写、全库搜索、`MD/SRT/TXT` 导出、任务进度与取消）。
