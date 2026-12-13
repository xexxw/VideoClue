# VideoClue · 声迹

**把收藏的视频、网课和会议录音变成能搜到原话和时间点的本地知识库。**

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776ab.svg)](pyproject.toml)
[![Zero Core Dependencies](https://img.shields.io/badge/Core%20Dependencies-0-17a673.svg)](pyproject.toml)
[![MCP Ready](https://img.shields.io/badge/MCP-Antigravity%20%7C%20Claude%20Code%20%7C%20Codex%20%7C%20DSH%20%7C%20WorkBuddy-6d5efc.svg)](#接入-ai-agentantigravity--claude-code--codex--dsh--workbuddy)
[![Glama MCP](https://img.shields.io/badge/Glama-MCP%20Server-17a673.svg)](https://glama.ai/mcp/servers/xexxw/VideoClue)

记得老师讲过“机会成本”，却忘了在哪一节？导入课程后，搜一次就能看到各集的原话与时间戳。支持导出 SRT、TXT 和 Markdown，B 站和 YouTube 的笔记还可点击时间戳回到原片。

| 想做什么 | 从这里开始 | 需要准备 |
|---|---|---|
| 先试试跨视频搜索 | [导入样例字幕，启动网页](#手动快速开始cli--本地-web-ui) | Python 3.10+，核心无第三方 Python 依赖 |
| 转写本地音视频 | [安装本地语音识别](#开启本地离线转写qwen3-asr) | FFmpeg、对应运行时和模型 |
| 处理视频链接 | [查看平台支持](#复制分享链接能直接转写吗) | 网络访问，部分来源需要 yt-dlp、登录或本地转写 |
| 边看边收藏 | [安装 Chrome / Edge 扩展](extensions/videoclue-clipper/README.md) | 本机服务、可用的转写引擎和首次配对 |
| 让 Agent 筛选、总结、问答 | [部署与对话示例](#交给-ai-agent-一键部署与使用推荐) | 支持 MCP 的客户端 |

字幕和索引保存在本机。检索使用 SQLite FTS5（trigram），不可用时回退到普通查询。用 FFmpeg 可从本地视频按时间截取画面。配置好本地模型后，已有媒体可离线转写。云端识别、外部模型和宿主 Agent 可能接收音频或字幕，处理敏感资料前请核对引擎与模型设置。桥接模式使用宿主的模型额度。

## 复制分享链接能直接转写吗？

网页可粘贴含一条 HTTP(S) 链接的分享文案，命令行请给整段文案加引号。优先读取平台字幕，缺失时需能获取音频且已配置转写引擎。

- **B 站、YouTube** 支持单视频和合集。B 站支持 b23.tv 短链及分 P。部分字幕或音频需要账号权限。
- **抖音、小红书（实验性）** 可尝试单条视频详情页或分享短链，图文笔记不适用。解析失败时，在详情页使用扩展的「快速导入直链媒体」。没有可用直链时，可在正常播放的标签页录音，停止后转写。信息流首页可能无法保留作品链接，作者也可能缺失。
- **已有本地文件** 可用 `python3 -m vs_core transcribe "课程.m4a" --url "原视频详情页地址" --title "课程名" --author "作者"`。通用网页按页面地址和文件内容区分媒体。同页不同文件可分别入库，重新编码后可能视为新文件。

只处理有权使用的内容。若需向 yt-dlp 提供登录态，可将 `VS_YT_COOKIES_FILE` 设为单站点 Netscape 格式 Cookie 文件路径（支持 `~`，运行时使用临时副本）。反馈问题时请移除 Cookie、分享令牌及个人路径。

## 交给 AI Agent 一键部署与使用（推荐）

打开本项目目录作为你的 Agent 工作区（**Antigravity / Claude Code / Codex / DSH / WorkBuddy** 均可），把下面这段话直接发给它：

> 读取当前目录的 README.md，按「Agent 自动部署步骤」部署 VideoClue。先导入内置样例，查找「低估值」并返回时间戳；再按本机硬件准备本地转写环境。如果我给了音视频路径，用它验收转写、检索和导出，并告诉我所用引擎和接入状态。

### 接入后你可以这样直接对话

```text
把这段本地会议录音转为中文字幕，找出提到“试点用量”的时间点，并导出 SRT。
看看这位 B站 UP 主最近半年超过 15 分钟、讲宏观估值且不是直播切片的视频，列出来我确认后批量转写并做合集总结。
把刚刚入库的 B 站视频导出为带原片跳转链接的 Markdown。
从这份本地视频文件里截取 05:20 的 PPT 画面。
检查 VideoClue 当前本地 ASR 运行时和模型有没有明显更新。
```

<details>
<summary><b>Agent 自动部署步骤（点击展开，供 Agent 读取执行）</b></summary>

1. **确认核心可启动**：在仓库根目录运行 `python3 -m vs_core import-file data/sample.srt` 与 `python3 -m vs_core search "低估值"`（Windows 用 `py -3`），确认返回 `00:00` 和 `01:13` 两处命中。
2. **准备本机离线转写**：仅处理已有字幕时可跳过；需要处理音视频或无字幕的网络视频时，运行 `python3 -m vs_core asr-profiles` 查看硬件推荐，按「开启本地离线转写」安装 Python 3.12、FFmpeg 与对应档位权重（已有有效模型直接复用；下载前向用户说明来源和磁盘占用）。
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
python3 -m vs_core export VIDEO_KEY --fmt md --out notes.md                     # 导出 Markdown，支持的平台附原片跳转链接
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
- `coverage` 估算时间覆盖率，不代表文字准确率。普通字幕会受片尾静音影响；录音从中途开始或原片时长未知时标为 `partial_recording`。看到它或 `suspected_partial` 时请核对原片，避免把片段当作全文。仅在确认替换已有结果时使用 `--force`。
- `videoclue bili-login` 保存到数据目录。若返回 `active=false`，请检查优先使用的外部 `VS_BILI_COOKIES_FILE`，扫码不会覆盖该文件。

## 文档与开发

- [MCP 工具参考](skills/videoclue/references/mcp_tools.md) · [ASR 选型与更新流程](skills/videoclue/references/asr_selection.md) · [本地模型配置](docs/asr-profiles.md) · [验证记录](docs/validation.md)
- [WorkBuddy 接入指南](部署给WorkBuddy.md) · [变更日志](CHANGELOG.md) · [参与贡献](CONTRIBUTING.md) · [安全策略](SECURITY.md)
- 回归测试：`python3 -m unittest discover -s tests -t . -v`

源码以 [MIT](LICENSE) 许可开源。外部工具与模型权重由使用者按对应开源协议获取；本项目与腾讯 WorkBuddy 各自独立。
