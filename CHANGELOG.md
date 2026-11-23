# Changelog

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
