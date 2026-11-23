# VideoClue 快速开始

把项目目录解压到固定位置。在包含本文件的目录运行 [README](README.md) 的命令。

## 如果你是正在部署的 Agent

1. 确认 Python、操作系统和硬件。先用 `python -m vs_core import-file data/sample.srt` 和 `python -m vs_core search "低估值"` 验证字幕库。Mac 可用 `python3`，Windows 可用 `py -3`。
2. 需要从本地音视频生成字幕时，用 `python -m vs_core asr-profiles` 查看推荐，按 [本地模型配置](docs/asr-profiles.md) 安装本机档。Apple Silicon 只安装 MLX；Windows 核显档用 ONNX；满足要求的 NVIDIA 主机按 CUDA 安装。若有自定义 `.env` 或模型目录，先检查现有路径，再决定是否下载。
3. 用 `python -m vs_core doctor --check` 查看引擎与 FFmpeg，再转写一段实际本地音频并检索，记录引擎和时间戳精度。缺少音频时，报告完成字幕样例验证，实际转写待测。
4. WorkBuddy 用 [部署指南](部署给WorkBuddy.md) 注册。其他 stdio MCP 客户端用同一指南生成配置，按各客户端格式导入，再调用 `get_status` 和 `search_subtitles`。
5. 用户要求联网复选模型时，先读本机能力和 [选型流程](skills/videoclue/references/asr_selection.md)，核对正式权重、运行时和本机实测。记录本次做过的检查和待验证项。

网络视频可能需要账号 Cookie 或额外工具。首次只验证字幕样例和本地音频时可以跳过。现有项目数据位于 `data/` 或 `VS_DATA_DIR` 指定目录。
