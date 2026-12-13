# VideoClue · 声迹

**零依赖本地音视频转写、时间戳全文检索与多 Agent MCP 工作台**

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776ab.svg)](pyproject.toml)
[![Zero Core Dependencies](https://img.shields.io/badge/Core%20Dependencies-0-17a673.svg)](pyproject.toml)
[![MCP Ready](https://img.shields.io/badge/MCP-Antigravity%20%7C%20Claude%20Code%20%7C%20Codex%20%7C%20DSH%20%7C%20WorkBuddy-6d5efc.svg)](#接入-ai-agentantigravity--claude-code--codex--dsh--workbuddy)
[![Glama MCP](https://img.shields.io/badge/Glama-MCP%20Server-17a673.svg)](https://glama.ai/mcp/servers/xexxw/VideoClue)

把 **本地音视频、会议录音、B站、YouTube 及任意 `yt-dlp` 支持的视频/播客链接** 变成带精确时间戳的本地字幕知识库。  
平台字幕可用时秒级入库，缺失时自动走本地 **Qwen3-ASR** 离线转写；支持 **SQLite FTS5 跨视频秒搜**、**Agent 批量非标筛选某 UP 主视频**、**可点击跳回原片的 Markdown 导出**与**按需关键帧抽图**。

---

## 复制分享链接能直接转写吗？

网页输入框可粘贴包含**一条** HTTP(S) 链接的分享文案。CLI 请将整段文案作为一个带引号的参数。

- **B 站**支持视频页和 b23.tv 短链。部分字幕需要登录。取不到字幕时，需能读取音频并已配置语音识别。
- **抖音、小红书（实验性）**支持尝试解析单条视频（可自动从分享文案提取单条链接，识别抖音 `video`/`modal_id` 和小红书 `explore`/`discovery/item` 地址，短链受控最多 3 跳跳转；图文笔记不适用）。
- 由于平台反爬与登录限制，直接链接解析并不保证对所有视频稳定成功（尚未宣称全量稳定支持）。若解析失败，推荐两种零逆向方式：
  1. **Chrome / Edge 浏览器扩展（实验原型）**：加载 `extensions/videoclue-clipper/`，仅限连接本机 `http://127.0.0.1:8765`（首次使用需通过 6 位配对码在本机 VideoClue 网页端由用户明确批准，并支持随时撤销），支持「快速导入直链媒体」与「录制当前标签页音频（播完后转写，基于后台 Offscreen `tabCapture`，不含 DRM 保护内容）」。
  2. **本地音视频带原链接入库**：`python -m vs_core transcribe <文件> --url "<原视频链接>" --title "<标题>" --author "<作者>"`，或通过 MCP `start_transcribe` 传入 `source_url`，入库后保留原链接追溯与去重。
- 如需配置 `yt-dlp` 登录态，可将 `VS_YT_COOKIES_FILE` 设为单站点 Netscape 格式 Cookie 文件路径（支持 `~` 展开，调用时自动使用临时副本，不修改原文件）。切勿将 Cookie 或带 `xsec_token` 等令牌的链接贴到公开反馈中。
- **许可与安全边界**：VideoClue 核心代码与扩展均为 MIT 协议、零第三方核心依赖，不内置任何逆向签名爬虫；仅在本机处理用户有权访问的内容。

## 为什么选择 VideoClue？

- **零核心依赖，解压即跑**：核心全由 Python 标准库 + SQLite 构成，无 Docker、无 Node/React 构建链，CLI、轻量 Web UI 与 MCP 服务开箱即用。
- **跨视频知识库 & 全库秒搜**：内置 SQLite FTS5 `trigram` 中文倒排索引，跨几十个视频毫秒定位某句话出现在哪一集、哪一秒，支持合集级观点演进汇总。
- **Agent 原生协同，零二次付费**：标准 stdio MCP + `SKILL.md` 双形态扩展，原生支持 **Antigravity、Claude Code、Codex、DSH（DeepSeek Harness）、WorkBuddy**；桥接模式（`VS_LLM_MODE=agent`）直接复用当前宿主 Agent 的模型额度，无需另配 LLM API Key。
- **UP 主 / 频道非标批量筛选转写**：先用 `discover_videos` 拉取候选列表，由 Agent 按自然语言语义筛选（如“近半年超过 15 分钟、讲宏观估值、排除直播切片”），确认后 `start_batch_import` 自动批量转写并归集总结。
- **三档本地 Qwen3-ASR + 自主追新**：开箱适配 Apple Silicon（MLX）、Windows CPU（ONNX INT8）与 NVIDIA GPU（CrispASR CUDA），100% 离线保护隐私，并支持 `check_asr_updates` 自动检测上游运行时新版本。
- **笔记友好**：Markdown 导出自动生成可点击回跳 B站 / YouTube 原片的 `[MM:SS]` 链接；内置 `capture_frame` 可按时间戳精准抽取本地视频 PPT/图表关键帧。

---

## 交给 AI Agent 一键部署与使用（推荐）

打开本项目目录作为你的 Agent 工作区（**Antigravity / Claude Code / Codex / DSH / WorkBuddy** 均可），把下面这段话直接发给它：

> 读取当前目录的 README.md，按「Agent 自动部署步骤」部署 VideoClue。先导入内置样例，查找「低估值」并返回时间戳；再按本机硬件准备本地转写环境。如果我给了音视频路径，用它验收转写、检索和导出，并告诉我所用引擎和接入状态。

### 接入后你可以这样直接对话

```text
把这段本地会议录音转为中文字幕，找出提到“试点用量”的时间点，并导出 SRT。
看看这位 B站 UP 主最近半年超过 15 分钟、讲宏观估值且不是直播切片的视频，列出来我确认后批量转写并做合集总结。
把刚刚入库的视频导出为带原片跳转链接的 Markdown，并把 05:20 的 PPT 画面截一张图。
检查 VideoClue 当前本地 ASR 运行时和模型有没有明显更新。
```

<details>
<summary><b>Agent 自动部署步骤（点击展开，供 Agent 读取执行）</b></summary>

1. **确认核心可启动**：在仓库根目录运行 `python3 -m vs_core import-file data/sample.srt` 与 `python3 -m vs_core search "低估值"`（Windows 用 `py -3`），确认返回 `00:00` 和 `01:13` 两处命中。
2. **准备本机离线转写**：仅处理已有字幕时可跳过；需要处理音视频或网络链接时，运行 `python3 -m vs_core asr-profiles` 查看硬件推荐，按「开启本地离线转写」安装 Python 3.12、FFmpeg 与对应档位权重（已有有效模型直接复用；下载前向用户说明来源和磁盘占用）。
3. **注册 MCP 连接器**：使用下方 `workbuddy_setup.py --client <name>` 为当前客户端写入或打印配置（迁移已有配置加 `--update`）。连接后调用 `get_status`、`import_local_file` 与 `search_subtitles` 验收；工具参数见 [MCP 工具参考](skills/videoclue/references/mcp_tools.md)。
4. **验收实际媒体**：执行 `python3.12 -m vs_core doctor --check`（网络视频另查 `doctor --require-video`），并用本地音频完成一次「转写 → 检索 → 导出」闭环，报告引擎、耗时与时间戳。无音频样本时可用本机短语音离线验证。
5. **模型更新复核**：当 `get_status` 提示 `asr_freshness.review_due=true` 或用户主动询问时，调用 `check_asr_updates` 与 `get_asr_profiles`，按 [ASR 选型流程](skills/videoclue/references/asr_selection.md) 联网核对新版本并用同段录音实测对比后再切换。

</details>

---

## 接入 AI Agent（Antigravity / Claude Code / Codex / DSH / WorkBuddy）

VideoClue 的 MCP 服务走标准 stdio JSON-RPC 2.0，一条命令即可适配主流 Agent：

| 客户端 | 配置 / 写入命令 | 说明 |
|---|---|---|
| **Antigravity** | `python3 workbuddy_setup.py --client antigravity --update` | 写入 `~/.gemini/antigravity/mcp_config.json` 与 Skill（`VS_LLM_MODE=agent`） |
| **Claude Code** | `python3 workbuddy_setup.py --client claude-code --print-config` | 打印 `mcpServers` JSON 与 `claude mcp add` 命令 |
| **Codex** | `python3 workbuddy_setup.py --client codex --print-config` | 打印 `~/.codex/config.toml` 的 `[mcp_servers.videoclue]` 片段 |
| **DSH（DeepSeek Harness）** | `python3 workbuddy_setup.py --client dsh --print-config` | 打印 DSH MCP 面板可导入的 JSON 与 `skills/videoclue` 挂载路径 |
| **WorkBuddy** | `python3 workbuddy_setup.py --update` | 写入 `~/.workbuddy/mcp.json` 与 Skill（支持 `sh setup.sh` / `一键安装.bat`） |
| **其他 MCP 客户端** | `python3 workbuddy_setup.py --client generic --print-config` | 打印通用 stdio MCP JSON |

> 桥接模式（`VS_LLM_MODE=agent`，兼容旧值 `workbuddy` / `bridge`）复用当前宿主 Agent 模型；若想在 CLI 或 Web UI 中独立调用总结/问答，可在 `.env` 中配置 OpenAI 兼容 LLM（参考 [.env.example](.env.example)）。

---

## 手动快速开始（CLI / 本地 Web UI）

> 仅处理已有字幕时，只需 **Python 3.10+**，无需安装任何第三方库。

```sh
# 1. 克隆仓库并进入目录
git clone https://github.com/xexxw/VideoClue.git
cd VideoClue

# 2. 导入内置样例字幕并验证时间戳全文检索（命中 00:00 与 01:13）
python3 -m vs_core import-file data/sample.srt
python3 -m vs_core search "低估值"

# 3. 启动轻量本地 Web UI（默认 http://127.0.0.1:8765）
python3 -m vs_core serve
```

> Windows 用户将 `python3` 替换为 `py -3`。也可通过 `pip install .` 安装全局命令 `videoclue`。

---

## 开启本地离线转写（Qwen3-ASR）

先安装原生 **Python 3.12** 与 **FFmpeg**（网络链接另需 `yt-dlp`）。首次安装需联网下载模型权重，之后可完全离线运行（设 `HF_HUB_OFFLINE=1`）：

| 硬件平台 | 安装方式 | 默认本地模型 |
|---|---|---|
| **自动检测（推荐）** | `python3.12 setup_asr.py auto`（Windows：`py -3.12 setup_asr.py auto`） | 自动匹配 Apple Silicon MLX / NVIDIA CUDA / CPU ONNX |
| **Apple Silicon Mac** | `python3.12 setup_asr.py apple-silicon` | Qwen3-ASR 1.7B MLX 8-bit + ForcedAligner（词级对齐） |
| **Windows NVIDIA CUDA（≥6 GB VRAM）** | `py -3.12 setup_asr.py windows-nvidia` | Qwen3-ASR 1.7B Q8_0 GGUF + ForcedAligner（CrispASR CUDA） |
| **Windows NVIDIA CUDA（大陆极速）** | `py -3.12 setup_asr.py windows-cuda-whisper --mirror cn` | Faster-Whisper + CUDA 12 运行库（纯 PyPI/HF 镜像，绕开大体积 GitHub 包） |
| **Windows x64 CPU** | `py -3.12 setup_asr.py windows-cpu` | Qwen3-ASR 0.6B ONNX INT8（CPU 推理） |

> **中国大陆网络加速**：以上任意安装命令后追加 **`--mirror cn`**（或设环境变量 `VS_MIRROR=cn`），会自动切换 **清华 PyPI 源**、**`hf-mirror.com`** 与 **GitHub 镜像加速通道**（也可用 `VS_GITHUB_MIRROR` 指定自定义反代前缀）。Windows NVIDIA 用户若 GitHub Releases 较慢，优先使用 `windows-cuda-whisper --mirror cn`。

安装后验证：

```sh
python3.12 -m vs_core doctor --check
python3.12 -m vs_core transcribe "/absolute/path/会议录音.m4a" --language zh
```

详细配置、云端 ASR 兜底与排障见 [本地模型配置](docs/asr-profiles.md)，实测数据见 [验证记录](docs/validation.md)。

---

## 常用 CLI 命令速查

```sh
python3 -m vs_core discover "https://space.bilibili.com/<mid>/video" --limit 30   # 发现 UP 主候选视频
python3 -m vs_core process "https://www.bilibili.com/video/BV..."                 # 导入单视频或合集
python3 -m vs_core transcribe "/abs/path/audio.m4a" --language zh                 # 本地音视频离线转写
python3 -m vs_core search "关键词"                                                 # 跨视频时间戳检索
python3 -m vs_core export <video_key> --fmt md --out notes.md                     # 导出带原片跳转的 MD/SRT/TXT
python3 -m vs_core capture-frame "/abs/path/video.mp4" 320 --out slide.jpg        # 按秒数截取关键帧
python3 -m vs_core asr-profiles --check-updates                                   # 检查上游 ASR 运行时更新
python3 -m vs_core doctor --check --require-video                                 # 完整环境与依赖自检
```

需要登录才能读取 B 站字幕或下载音频时，在本机私有 `.env` 配置 `VS_BILI_COOKIES_FILE`，指向该账号导出的 Netscape 格式 B 站 Cookie 文件。也可以单独配置 `VS_BILI_SESSDATA`。充电或会员视频需要账号本身具有访问权限。遇到 `preview_only` 时，确认账号能播放完整视频，再更新 Cookie 文件并重试。请把 Cookie 文件放在项目目录外，避免提交或同步凭据。

---

## 快速定位和导出字幕

```sh
videoclue search "人工智能" --mode exact --context 15 --compact
videoclue subtitles VIDEO_KEY --start 120 --end 180 --compact
videoclue export --author "作者名" --out 作者总集.md
videoclue export --collection COLLECTION_ID --out 合集.md
videoclue export --keys KEY1 KEY2 --out 选集.md
```

- `process` 处理普通 BV 链接指向的视频或指定分 P。显式 `?season_id=…` 处理整季，挑选多条链接用 `batch-import`。
- 时间单位为秒，返回与左闭右开区间相交的完整字幕。搜索默认 `auto`，字面无命中才扩展。严格区分大小写用 `exact`，需要补充扩展结果用 `fuzzy`。相交上下文只返回一次，通过 `context_ref` 找同一响应中的 `context_id`。
- 多条导出使用 Markdown。作者名精确匹配，按发布时间倒序排列。键列表按输入顺序去重。单条仍支持 SRT、TXT 和 Markdown。
- `coverage` 按末条字幕结束时间与已知时长之比估算。字幕或音频不足 70% 标记 `suspected_partial`，默认保护已覆盖至少 85% 的旧字幕。确认替换用 `--force`。片尾静音也可能触发提示，`complete` 不保证逐字准确，历史或缺少时长的记录可能为 `unknown`。
- `videoclue bili-login` 保存到数据目录。若返回 `active=false`，请检查优先使用的外部 `VS_BILI_COOKIES_FILE`，扫码不会覆盖该文件。

## 文档与开发

- [MCP 工具参考](skills/videoclue/references/mcp_tools.md) · [ASR 选型与更新流程](skills/videoclue/references/asr_selection.md) · [本地模型配置](docs/asr-profiles.md) · [验证记录](docs/validation.md)
- [WorkBuddy 接入指南](部署给WorkBuddy.md) · [变更日志](CHANGELOG.md) · [参与贡献](CONTRIBUTING.md) · [安全策略](SECURITY.md)
- 回归测试：`python3 -m unittest discover -s tests -t . -v`

源码以 [MIT](LICENSE) 许可开源。外部工具与模型权重由使用者按对应开源协议获取；本项目与腾讯 WorkBuddy 各自独立。
