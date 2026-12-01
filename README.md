# VideoClue · 声迹

把视频和录音变成可检索的时间戳字幕。声迹接受本地音视频、本地字幕以及 B站和 YouTube 链接。平台字幕可用时直接入库，其余音频按配置转写。用 CLI、浏览器或 WorkBuddy 搜索内容、回看时间点、导出字幕，或按字幕总结和问答。

## 交给 WorkBuddy 或其他 Agent 开箱使用

**打开解压后的 VideoClue 目录作为 Agent 的工作区，然后把下面这段话发给它。**

> 读取当前目录的 README.md，按「Agent 执行步骤」部署 VideoClue。先导入内置样例，查找「低估值」并返回时间戳。然后按本机硬件配置本地转写。如果我给了音视频路径，用它验收转写、时间戳检索和字幕导出。告诉我用的是哪个引擎、做过哪些实测，以及客户端是否还需要手动启用连接器。

### Agent 执行步骤

1. **确认能启动。** 先进入 README 所在目录，用 Python 3.10 或更新版本执行下方表格里的「导入附带字幕样例」，再运行 `python -m vs_core search "低估值"`。Mac 用 `python3`，Windows 用 `py -3`。预期结果含 `00:00` 和 `01:13` 两处命中。这一步只需要 Python，完成后即可处理已有字幕。
2. **部署视频能力时，先让本机转写就绪。** 如果任务是部署 VideoClue 或处理视频链接，默认检查并准备本地转写，因为平台字幕可能不可用。仅处理已有字幕时可跳过。 用 `python -m vs_core asr-profiles` 查看硬件和推荐方案。按本页「开启本地音视频转写」的命令准备 Python 3.12、FFmpeg 和模型；已有模型先检查有效性再复用。Apple Silicon 走 MLX，Windows x64 CPU 走 ONNX，Windows NVIDIA GPU（≥8 GiB 显存）走 CUDA。下载前说明来源和磁盘占用。若用户已授权部署，在客户端权限内继续执行；遇到系统权限或客户端确认时说明阻塞。
3. **接入当前客户端。** WorkBuddy 用下方表格里的注册命令，迁移已有 VideoClue 安装时加 `--update`。请用户在 WorkBuddy 的「自定义连接器」启用 `videoclue`，安装或切换模型之后也需要重启连接器。连接后调用 `get_status`，然后用 `import_local_file` 导入样例绝对路径并调用 `search_subtitles` 检查。其他 stdio MCP 客户端用 `python workbuddy_setup.py --print-config` 取得绝对路径配置，按客户端格式注册。只有终端功能的 Agent 可直接调用 `python -m vs_core`，也能完成导入、转写、检索和导出。工具参数见 [MCP 工具参考](skills/videoclue/references/mcp_tools.md)。
4. **验收实际媒体。** 执行 `doctor --check`，核对 FFmpeg 和预期引擎，再用用户提供的音视频绝对路径实际转写。MCP 走 `start_transcribe` → `get_job` → `search_subtitles`，再用 CLI 的 `export` 写出字幕；CLI 走 `transcribe` → `search` → `export`。报告引擎、耗时和至少一个有效时间戳。只有样例字幕时，仍须检查 ASR 运行时、权重和 FFmpeg；可用本机生成的短语音离线验收。有可用引擎但尚未实际转写时，报告「运行时就绪，转写待实测」。仅样例或 MCP 握手成功时，报告「字幕功能就绪」。B站／YouTube 导入前运行 `python -m vs_core doctor --require-video`。缺少 FFmpeg、yt-dlp 或本地 ASR 时退出码为 1，先补齐再复查。该命令验证依赖，平台链接和实际转写结果单独记录。WorkBuddy 自带 Python 可用于 MCP；如果版本不是 3.12，用独立的 Python 3.12 建立转写环境。
5. **需要更新模型时再联网。** 调用 `get_asr_profiles` 或 `asr-profiles` 获取本机基线，按 [ASR 选型流程](skills/videoclue/references/asr_selection.md) 核对模型权重、运行时和设备兼容性。用同一段本地录音比较转写和时间戳后，再更新默认配置。

## 下载后怎么用

解压源码或便携包到长期存放的位置。在终端进入含有本 README 的目录。只处理已有字幕时，Python 3.10+ 即可启动，核心无需安装第三方库。

| 任务 | Apple Silicon Mac | Windows x64 |
|---|---|---|
| 导入附带字幕样例 | `python3 -m vs_core import-file data/sample.srt` | `py -3 -m vs_core import-file data/sample.srt` |
| 浏览器打开字幕库 | `python3 -m vs_core serve` | `py -3 -m vs_core serve` |
| 注册 WorkBuddy 连接器 | `sh setup.sh` | `py -3 -X utf8 workbuddy_setup.py` |

导入样例后，用 `search "低估值"` 替换第一行命令中的 `import-file data/sample.srt`，验证时间戳检索。浏览器入口为 `http://127.0.0.1:8765`。连接器安装后，在 WorkBuddy 的自定义连接器中启用 `videoclue`。已有安装可加 `--update` 迁移。其他支持 stdio MCP 的客户端可读取 [接入指南](部署给WorkBuddy.md) 获取配置。

### 开启本地音视频转写

先安装原生 Python 3.12 和 FFmpeg。首装需要联网下载对应权重，后续可离线使用。

| 机器 | 安装方式 | 本地模型 |
|---|---|---|
| Apple Silicon Mac | `python3.12 setup_asr.py apple-silicon` | Qwen3-ASR 1.7B MLX 8-bit + ForcedAligner |
| Windows x64 CPU | `py -3.12 setup_asr.py windows-cpu` | Qwen3-ASR 0.6B ONNX INT8，CPU 推理 |
| Windows NVIDIA CUDA (≥8 GB VRAM) | 按 [CUDA 安装步骤](docs/asr-profiles.md#windows--nvidia-cuda) 配置 CrispASR 与驱动 | Qwen3-ASR 1.7B Q8_0 GGUF + ForcedAligner |

Mac 安装脚本只准备 MLX。Windows CPU 方案只下载到运行该命令的 Windows 机器。安装后的检查示例：

```sh
python3.12 -m vs_core doctor --check
python3.12 -m vs_core transcribe "/absolute/path/会议录音.m4a" --language zh
```

Windows 用 `py -3.12`，音频路径请换成 Windows 绝对路径。看到 `doctor` 列出预期引擎后，再检查真实录音是否生成有内容、时间合理的字幕。默认配置、依赖安装及故障排查见 [本地模型配置](docs/asr-profiles.md)。Mac 实测见 [验证记录](docs/validation.md)，两台 Windows 的速度和完整链路需在对应真机验证。

可用 `python -m pip install .` 安装核心 CLI，命令为 `videoclue`。从源码启动时数据默认在 `data/`，通过已安装的 CLI 首次运行时默认在 `~/.videoclue/`。用 `VS_DATA_DIR` 可指向已有字幕数据库目录。

### 调优和诊断

- `transcribe` 默认自动识别语言，单语录音可指定 `--language zh` 或 `en`。媒体文件、语言、实际推理后端及其模型配置一致时会复用字幕。旧库的字幕仍可检索，首次重新导入时会记录模型配置。若在原路径覆盖了权重，可传 `--force` 重跑。
- `doctor --check --settings` 检查 ffmpeg、yt-dlp、推理运行时和脱敏配置。要确认模型能加载并产出字幕，运行一次实际转写。离线使用已下载的 Hugging Face 模型可设 `HF_HUB_OFFLINE=1`。
- 音频先提取为 16 kHz 单声道。每个 CLI、Web 或 MCP 服务进程同一时刻处理一份 ASR，工作进程结束后释放模型内存。并行开多个应用进程时，各自会分配推理资源。
- 只有明确设置 `VS_ASR_API_KEY` 或选择 `VS_ASR_ENGINE=openai` 才启用云 ASR。参照 [.env.example](.env.example) 指定兼容的 endpoint 和模型。设置 `VS_ASR_ENGINE=off` 可仅使用字幕。
- YouTube 需要可用的 yt-dlp，平台限制可能额外要求 Cookie 或 PO Token。可将 Deno 添加到 PATH，或设置 `VS_YTDLP_JS_RUNTIME=deno:/absolute/path/to/deno` 让桌面客户端找到执行文件。参见 [yt-dlp 对 JavaScript 运行时的说明](https://github.com/yt-dlp/yt-dlp/wiki/EJS)。B站官方字幕可能需要 `VS_BILI_SESSDATA`。网络导入依赖实际可访问性，遇到平台限制仍可导入已有字幕或本地媒体。

## WorkBuddy 与其他主流 Agent（Antigravity / Codex / Claude Code）

VideoClue 的 MCP 服务走标准 stdio JSON-RPC 2.0，不绑定单一客户端。使用 `workbuddy_setup.py --client <name>` 可按目标客户端生成或写入对应配置与 Skill：

| 客户端 | 写入或打印配置命令 | 说明 |
|---|---|---|
| WorkBuddy | `python3 workbuddy_setup.py --update` | 写入 `~/.workbuddy/mcp.json` 与 Skill |
| Antigravity | `python3 workbuddy_setup.py --client antigravity --update` | 写入 `~/.gemini/antigravity/mcp_config.json` 与 Skill |
| Claude Code | `python3 workbuddy_setup.py --client claude-code --print-config` | 打印 `mcpServers` JSON 与 `claude mcp add` 命令 |
| Codex | `python3 workbuddy_setup.py --client codex --print-config` | 打印 `~/.codex/config.toml` 的 `[mcp_servers.videoclue]` 片段 |
| 其他 MCP 客户端 | `python3 workbuddy_setup.py --client generic --print-config` | 打印通用 stdio MCP JSON |

客户端注册、升级、迁移和卸载见 [接入指南](部署给WorkBuddy.md)。

- **UP 主 / 频道批量条件筛选转写**：Agent 可先调 `discover_videos` 拉取 B站 UP 主空间或 YouTube 频道的候选元数据，由 Agent 做非标语义筛选并估算时长，用户确认后再调 `start_batch_import` 批量转写并自动归集总结。
- **自主发现模型与运行时更新**：`get_status` 会在基线超过 30 天未复核时返回 `asr_freshness.review_due=true`；调用 `check_asr_updates`（或 CLI `python -m vs_core asr-profiles --check-updates`）可轻量核对上游 GitHub Release，再结合 Agent 联网搜索按 [ASR 选型流程](skills/videoclue/references/asr_selection.md) 评估新一代 ASR 模型。
- **桥接与直连模式**：Bridge 模式（`VS_LLM_MODE=agent`，兼容旧值 `workbuddy` / `bridge`）复用当前宿主 Agent 的模型与额度；CLI 或 Web 独立调用总结时可改用 `.env` 中的 OpenAI 兼容 LLM 配置。

```text
把这段本地录音转为中文字幕，找出提到“降息周期”的时间点。
看看这位 B站 UP 主最近半年超过 15 分钟、讲宏观估值且不是直播切片的视频，列出来我确认后批量转写并汇总。
检查 VideoClue 当前本地 ASR 运行时和模型有没有明显更新。
```

转写结果、字幕、搜索索引和后台任务进度均持久化于本地 SQLite；服务重启后仍可通过 `get_job` 查看历史任务结果，或用 `list_videos` 检查已落库视频。

## 构建与验证

`python -m unittest discover -s tests -t . -v` 运行核心和 MCP 回归。GitHub Actions 配置覆盖 macOS、Windows、Ubuntu 的 Python 3.10/3.12 核心测试和打包。对应的真机与模型运行结果见 [验证记录](docs/validation.md)。开发方式见 [CONTRIBUTING](CONTRIBUTING.md)。安全问题按 [SECURITY](SECURITY.md) 报告。

源码使用 [MIT](LICENSE) 许可。外部工具、模型权重和运行时由使用者按安装文档获取。项目与腾讯 WorkBuddy 各自独立。
