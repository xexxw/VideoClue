# Changelog

## 0.4.0

- 新增 UP 主/频道发现与 Agent 非标筛选批量转写闭环：`discover_videos`、`start_batch_import`（自动归集与 `subtitle_only` 选项）、`cancel_job`、`export_subtitles`、`delete_video`。
- 存储层新增视频元数据（`author`/`published_at`/`description`）、SQLite 任务进度与终态持久化（重启可回查）以及 FTS5 `trigram` 中文倒排索引。
- 多 Agent 一键/标准接入：`workbuddy_setup.py --client` 支持 `antigravity`、`codex`、`claude-code`、`workbuddy`、`generic`，并新增中性桥接模式别名 `VS_LLM_MODE=agent` / `bridge`；桥接模式下 `tools/list` 自动隐藏同步分析工具。
- 新增轻量化模型/运行时自主更新探测：`asr_freshness` 30 天基线提醒 + `check_asr_updates` 上游 Release 核对。
- Web UI 新增本地音视频转写、全库搜索开关、多格式导出（`MD`/`SRT`/`TXT`）及任务进度/取消面板。
- 新增通用 `yt-dlp` 兜底适配器（支持抖音、快手、播客等任意 `yt-dlp` 兼容链接）、Markdown 导出原片跳转时间戳链接、以及 `capture_frame` 按需关键帧抽图工具。
- P3 瘦身：移除废弃的 `funasr`、`whisper-local`（含 `asr_whisper_worker.py`）以及过时的 `videoseek`/`cuetrellis`/`shengji` 旧库/旧连接器迁移垫片，统一 logger、临时目录前缀与 `videoclue` CLI 入口，清理历史 `dist/` 旧包。

## 0.3.4

- 增加 `doctor --require-video` 视频依赖预检，并明确 Agent 部署验收标准。

## 0.3.3

- README 直接提供 Agent 部署、MCP 接入和验收指令。
- 批量写入字幕和全文索引，减少合集处理和后台任务的额外开销。
- 增加维护文档和持续集成检查。

## 0.3.2

- 新增按平台安装本地 ASR 的入口，Apple Silicon 安装 MLX，Windows CPU 安装 ONNX。
- 便携包补全 Agent 快速开始、MCP 接入和真实音频验收步骤。

## 0.3.1

- 英文名称统一为 VideoClue。新增 `videoclue` CLI、MCP 服务名和 WorkBuddy Skill。
- 部署器可迁移本项目原来的连接器条目。已有转写数据库可沿用。

## 0.3.0

- 默认三档本地 Qwen3-ASR，支持 Apple Silicon MLX、Windows CPU ONNX INT8 和 Windows NVIDIA CrispASR CUDA。
- MLX 按静音和最多约 30 秒的窗口转写，窗口内做 ForcedAligner 对齐并还原原始时间戳。ONNX CPU 用有声窗边界。
- 新增 CLI `asr-profiles`、MCP `get_asr_profiles` 和 WorkBuddy 联网选型 Skill。

## 0.2.0

- 项目显示名改为声迹 · ShengJi，新增 `shengji` 命令，保留 `videoverbatim`、`vs_core` 与 `videoseek` MCP 标识。
- Apple Silicon 支持 MLX Whisper，另提供 faster-whisper CPU INT8 和可选 NVIDIA 路径。新增本地音视频转写。
- WorkBuddy 支持后台导入、转写、总结、问答和轮询。同一进程可以在后台模型请求等待期间接收桥接回复。
- 隔离可选推理依赖，修正音频下载和临时文件生命周期，完善跨平台诊断、部署及构建。
- 自动选择模式只在单独配置 ASR API Key 时允许云端兜底。显式 `openai` 模式保留原有 LLM 凭据兼容行为。

## 0.1.0

- VideoVerbatim 初版，提供 B站与 YouTube 导入、本地字幕检索、Web、CLI 和 MCP。
