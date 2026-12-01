# Qwen 本地 ASR 配置

配置以 2026-11-23 核对的公开权重与运行时为基线。Qwen-Audio 3.1 ASR 已在 QwenCloud 提供服务，本文使用可下载到本机运行的 Qwen3-ASR。 [Qwen 官方权重](https://huggingface.co/Qwen/Qwen3-ASR-1.7B) · [QwenCloud 模型目录](https://docs.qwencloud.com/models/model-list-speech-recognition)

| 配置 | 目标硬件 | 转写和时间戳 |
|---|---|---|
| `apple-silicon` | Apple Silicon Mac（推荐 16 GB+ 统一内存） | Qwen3-ASR 1.7B MLX 8-bit + Qwen ForcedAligner MLX 8-bit，语音切段后逐字对齐 |
| `windows-cpu` | Windows x64 CPU（推荐 16 GB+ 内存） | Qwen3-ASR 0.6B ONNX INT8，4 CPU 线程，静音和短窗口决定字幕时间 |
| `windows-nvidia` | Windows x64 + NVIDIA CUDA GPU（≥8 GB 显存） | Qwen3-ASR 1.7B Q8_0 GGUF + Qwen 对齐器，CrispASR CUDA，VAD 切段 |

默认 `VS_ASR_PROFILE=auto`。Apple Silicon 选 MLX。Windows 检测到有至少 8 GiB 显存的 NVIDIA GPU 时优先选 CUDA，CUDA 运行时未就绪且 ONNX 已就绪时使用 ONNX。安装器只在对应目标平台下载模型。显式指定配置时按指定配置运行。FFmpeg 负责将输入转换为 16 kHz 单声道。yt-dlp 用于平台链接；本地媒体用 FFmpeg 即可。

## Apple Silicon

安装原生 arm64 Python 3.12 与 FFmpeg。使用 Homebrew 时可运行 `brew install python@3.12 ffmpeg`。在源码目录运行：

```sh
python3.12 setup_asr.py apple-silicon
python3.12 -m vs_core doctor --check
python3.12 -m vs_core transcribe "/absolute/path/会议录音.m4a" --language zh
```

两个已测试权重约占 3.5 GiB 磁盘。按源码目录下的默认路径读取本地文件。用户另有模型目录时，可用 `VS_QWEN_MLX_MODEL` 和 `VS_QWEN_MLX_ALIGNER` 指定路径。词级对齐失败时，保留原文并使用该语音窗的粗略时间；句级字幕正常由已对齐词的起止位置分组。

## Windows · x64 CPU

安装 Python 3.12 x64 与 FFmpeg，把 FFmpeg 加入 PATH、放在源码 `bin/`，或设置 `VS_FFMPEG_BIN`。此处使用 CPU 推理，避免依赖特定核显驱动或 Vulkan 后端组合。

```powershell
py -3.12 setup_asr.py windows-cpu
$env:VS_ASR_PROFILE = "windows-cpu"
py -3.12 -m vs_core doctor --check
py -3.12 -m vs_core transcribe "C:\Media\会议录音.m4a" --language zh
```

此档每个有声窗有开始和结束时间，对齐精度标为 `speech-window`。可用 `VS_QWEN_ONNX_DIR` 指向已有下载，用 `VS_ASR_THREADS` 调线程，默认 4。 [sherpa-onnx 模型与运行时](https://k2-fsa.github.io/sherpa/onnx/qwen3-asr/pretrained.html)

## Windows · NVIDIA CUDA

从 [CrispASR v0.8.55 发行页](https://github.com/CrispStrobe/CrispASR/releases/tag/v0.8.55) 下载 `crispasr-windows-x86_64-cuda.zip`，保留包内 DLL 和原目录结构。更新 NVIDIA 驱动，确认 `nvidia-smi` 能看到这块卡。如果驱动无法支持发行包的 CUDA 运行时，按 [发行方 Windows 安装说明](https://github.com/CrispStrobe/CrispASR/blob/main/docs/install.md) 核对相应的 Windows CUDA 包。

```powershell
$env:VS_ASR_PROFILE = "windows-nvidia"
$env:VS_CRISP_BIN = "C:/Tools/crispasr/crispasr.exe"
py -3.12 -m vs_core doctor --check
py -3.12 -m vs_core transcribe "C:\Media\会议录音.m4a" --language zh
```

首次转写由 CrispASR 下载 Qwen3-ASR 1.7B Q8_0、ForcedAligner 和 VAD 权重到 `.models/crispasr`，随后复用本地缓存。 Q8_0 ASR 权重约 2.51 GB。网络较慢时，可先下载 [CrispASR 对应的 ASR GGUF](https://huggingface.co/cstr/qwen3-asr-1.7b-GGUF/resolve/main/qwen3-asr-1.7b-q8_0.gguf) 和 [Qwen 对齐 GGUF](https://huggingface.co/cstr/qwen3-forced-aligner-0.6b-GGUF)，再通过下面的变量指定绝对路径。对齐和 VAD 使用严格模式，缺少对齐输出时报告任务失败。可用 `VS_CRISP_MODEL`、`VS_CRISP_ALIGNER` 指向本地 GGUF 文件，用 `VS_CRISP_QUANT` 或 `VS_CRISP_CACHE` 修改量化请求和缓存位置。若也要下载 B站／YouTube 媒体，可单独安装 yt-dlp，或安装到 `.venv-asr-qwen`。 [CrispASR CLI](https://github.com/CrispStrobe/CrispASR/blob/main/docs/cli.md)

## 磁盘占用

Mac 默认约 4 GiB，主要由两份 MLX 权重和独立 Python 环境构成。CPU 安装时需为压缩包与解压同时预留约 2 GiB，另留运行环境空间。安装完成后临时压缩包会清理。MLX 权重写入项目 `.models/`，pip 使用 `--no-cache-dir`。便携包仅包含源码、文档、样例字幕和安装入口。

## WorkBuddy

把要持久使用的环境项写入源码目录的 `.env`。例如 Windows CUDA 环境的 CrispASR 可配置两行：

```dotenv
VS_ASR_PROFILE=windows-nvidia
VS_CRISP_BIN=C:/Tools/crispasr/crispasr.exe
```

WorkBuddy 从图形界面启动时，应使用绝对路径指定外部二进制或模型目录。运行 `python workbuddy_setup.py --update` 并重新连接，之后可以这样请求：

> 检查声迹当前机器配置，联网搜索可本地运行的最新中文 ASR，为这台电脑选出更好的方案，并给出证据和配置。

`get_asr_profiles` 回传硬件、当前配置、预设和研究来源。已安装的 `videoclue` Skill 负责调用 WorkBuddy 的联网搜索能力，核对公开权重与该机运行时后给出选择。如果 WorkBuddy 会话没有联网搜索能力，仍可使用内置方案做离线转写。选型和正式转写各自启动；已授权更新时可按推荐改动配置并运行验收。

旧库继续读取原来的字幕。用新模型重新生成现有条目时，转写请求带上 `force=true`，CLI 用 `--force`。

## 0.3.0 验证范围

- M4／24 GB 走默认 MLX，短中文样本生成 5 条对齐字幕，约 187 秒静音回归样本生成 30 条对齐字幕。Windows CPU 预设在 M4 CPU 以相同 ONNX 运行时实跑。
- 使用真实安装的 WorkBuddy MCP 启动配置，在清理旧 Whisper 缓存后验证了硬件识别、模型资料入口、后台转写、轮询和中文检索。联网搜索由 WorkBuddy 会话调用其联网工具。
- 核对了 Windows x64／Python 3.12 ONNX 安装依赖、CrispASR 的 Windows CUDA 发行文件与 CLI 配置。两台 Windows 真机的驱动、速度及完整转写待验收。
