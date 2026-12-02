# Changelog

## 0.1.2

- 修复多进程共享 SQLite 时，其他进程查询 `get_job` 会将原进程仍在执行的 `PROCESSING` 任务误改写为 `FAILED` 的并发缺陷：任务表新增 `owner_pid`，跨进程查询先探测所属进程存活状态且保持只读不误写。
- 补齐 `skills/videoclue/SKILL.md` 中的后台任务终态列表，加入 `CANCELLED`，避免 Agent 在任务取消后持续轮询。
- 同步更新 DSH npm 壳包 `dsh-plugin-videoclue` 至 `0.1.2`，补充大陆加速（`--mirror cn`）与 `windows-cuda-whisper` 说明。

## 0.1.1

- 修复 CLI `batch-import` / `process` 全失败仍返回退出码 `0` 的问题：零产出且存在错误时统一返回退出码 `1`。
- 修复任务因进程重启中断后 `get_job` 仍返回 `status=PROCESSING` 的问题：自动转为终态 `FAILED`（`error.code=interrupted`）并回写 SQLite，避免 Agent 死循环轮询。
- 修复 `capture_frame` 中文文件名与同秒内多次抽帧文件名碰撞覆盖问题：默认文件名改为 `{stem}_{hash8}_{ms}ms.jpg`。
- 修复旧 SQLite 库（`unicode61`）误报 `trigram` 的问题：从 `sqlite_master` 读取真实建表定义并在 `stats()` 中如实暴露 `fts_tokenizer`。
- `setup_asr.py` 增强：新增 `--mirror cn` 大陆加速通道（清华 PyPI / `hf-mirror.com` / GitHub 代理与自动回退）、`auto` / `windows-nvidia` / `windows-cuda-whisper` 档位；CrispASR CUDA 包解压前强制校验上游官方 SHA-256 摘要；`windows-cuda-whisper` 自动补齐 `.env` 且 `select_engine` 支持自动回退已安装的 `faster-whisper` CUDA。
- 移除尚未发布到 PyPI 前的 `server.json` 占位声明，避免误导 `uvx` 自动部署。
- 新增 DSH（DeepSeek Harness）配置预设与轻量 npm 壳包 `dsh-plugin-videoclue`。

## 0.1.0

首个公开发布版本：

- 零第三方核心依赖的本地音视频转写与时间戳字幕检索库（SQLite + FTS5 `trigram` 中文倒排索引）。
- 支持本地音视频/字幕、B站（单视频/分P/合集/UP主空间）、YouTube（单视频/播放列表/频道）以及通用 `yt-dlp` 兜底链接。
- 默认三档本地 Qwen3-ASR 配置（Apple Silicon MLX、Windows x64 CPU ONNX、Windows NVIDIA CrispASR CUDA），附硬件探测、30 天基线自检与上游 Release 更新探测（`check_asr_updates`）。
- 完整 stdio MCP 服务与多 Agent 接入（WorkBuddy / Antigravity / Codex / Claude Code / 通用 MCP），支持 `VS_LLM_MODE=agent` 桥接复用宿主 Agent 模型额度。
- 支持 Agent 两阶段 UP 主/频道非标筛选与批量受控转写（`discover_videos` / `start_batch_import` / `cancel_job` / 自动归集）、可点击跳转原片的 Markdown 导出、以及 `capture_frame` 按需关键帧抽图。
- 内置零构建轻量 Web UI（支持本地音视频转写、全库搜索、`MD/SRT/TXT` 导出、任务进度与取消）。
