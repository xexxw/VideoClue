# 验证记录

## 0.1.5 · 2026-12-14（macOS M4 + Windows 11 真机验收）

- **macOS Apple M4（Python 3.14 / 3.12 + `qwen-mlx`）**：
  - 全量回归 144 项通过（含短媒体覆盖保护矩阵、同页多媒体隔离、平台字幕与本地 ASR 取消、5 个 JS 文件语法与扩展 `popup.js + background.js` 生命周期测试）。
  - 独立 Chromium 加载真实 `extensions/videoclue-clipper` 扩展，通过「发起配对 → 关闭弹窗 → Web UI 批准 → 重开自动领 Token → 手动选片 → 后台快速导入 → `qwen-mlx` 本地转写 → FTS5 全文检索」。
  - 实测 AAC `.m4a` 同页 9s/3s 双媒体独立入库与重复命中缓存，以及 11.15s 完整稿拒绝 9s 截断文件无 `force` 覆盖。
- **Windows 11（RTX 4070 SUPER · Python 3.13 + `qwen-crisp` CUDA + WorkBuddy）**：
  - 全量回归 144 项通过 / 1 项跳过（仅跳过 macOS MLX 运行时），Node 扩展生命周期测试通过。
  - `workbuddy_setup.py --update` 同步最新精简 Skill 并重连 MCP，确认 26 个工具与 `start_transcribe` 新参数生效（生产库 214 视频 / 69,838 段字幕）。
  - 实测 `browser_audio` 10s 片段（`clip_start=300` / `expected_duration=600`）经 `qwen-crisp` 转写并正确叠加时间戳偏移；实测 Web UI 6 位配对码审批与撤销全流程。
  - 实测登录态小红书真实详情页直链转写通过（156 秒、16 段对齐字幕、覆盖率 98.4%）；抖音详情页无独立 Cookie 时按设计降级返回 `next_action=browser_import`。

## 0.1.5 开发版 · 2026-12-13

- macOS 使用 Windows 数据库临时副本做迁移，迁移前后 SQLite quick_check 均通过。184 条视频、65,117 段字幕、等量 FTS 记录和 118 条任务数量一致。
- 在该副本上按作者生成 137 条视频的 Markdown，约 6 MB，单次内存生成约 0.19 秒。三个中文词的精确搜索附前后 10 秒上下文，单次约 2–9 毫秒。以上仅为本机样本，不代表 Windows 性能。
- Mac 本地 Qwen MLX 实测约 5 秒中文合成语音，得到一段字幕。扫码流程用模拟响应验证，Windows 扫码、充电内容访问和 GPU 推理待真机复测。

## 0.3.3 · 2026-11-23

- M4 本机通过 87 项回归测试。独立覆盖率环境跳过需要 NumPy 的测试，合并 HTTP 和 MCP 子进程后覆盖率为 67%。Ruff 静态检查和 JavaScript 语法检查通过。
- 以 4 万条合成字幕、每轮创建新 SQLite 库，连续三轮测量 FTS5 开启时的写入中位数。首次写入由 138 ms 降到 109 ms，覆盖写入由 230 ms 降到 196 ms。该对照仅测库写入。
- 通过已注册的 WorkBuddy MCP 命令，用 MLX 离线转写 24 秒中文 M4A，得到 5 条字幕。中文检索、SRT 导出和测试客户端回填的总结桥接通过。
- 用模拟乱序网络响应确认搜索结果只渲染最新一次请求。远端 CI 和两台 Windows 真机仍待运行。

## 0.3.2 · 2026-11-23

- Apple M4／24 GB 在仅保留 MLX 权重的情况下运行本地安装入口，复用已安装的运行时和权重。
- 使用本机 WorkBuddy 已注册的命令和精简 PATH，从项目外启动 MCP。24 秒中文 M4A 离线转写耗时约 5.9 秒，得到 5 条对齐字幕，可检索「推理额度」并导出 SRT。总结桥接由测试客户端回填。
- 87 项本地回归测试通过，覆盖字幕、HTTP、MCP、后台任务和 Windows CPU 权重包的模拟解压及复用。
- Windows 两台目标机的真实音频、驱动兼容和速度待验收。验收时检查 8745H 选中 `qwen-onnx`、4070 SUPER 选中 `qwen-crisp`，然后测试「转写 → 轮询 → 检索 → 导出」，重启后确认字幕可检索。

## 0.2.0 · Whisper 历史记录

## 设备和范围

2026-11-23 在 Apple M4（10 核，24 GB 统一内存）上测试。短样本对照使用 MLX Whisper 0.4.3、MLX 0.32.2 和本机已缓存权重。实际项目部署使用 Python 3.12 推理环境、MLX Whisper 0.4.3、MLX 0.32.4、FFmpeg 8.1.1。模型下载不计入短样本耗时。

短样本由 macOS `say` 生成，含中文技术词和数字（24.16 秒）、英文说明（15.93 秒）。每个模型和语种各启动一次独立进程，短样本共用同一解码设置（关闭前文条件）。用 `/usr/bin/time -l` 记录耗时和 peak memory footprint。峰值是该指标的实测值，不代表整机总占用。样本覆盖普通话和英语的干净语音。会议噪声、重叠说话、口音和长时间连续讲话的准确率待测。

| 本机缓存 | 磁盘 | 中文耗时 | 英文耗时 | 峰值内存，中 / 英 |
|---|---:|---:|---:|---:|
| Whisper Small MLX | 0.45 GiB | 4.01 s | 3.38 s | 1.63 / 1.58 GiB |
| Whisper Large v3 Turbo MLX | 1.50 GiB | 8.39 s | 7.42 s | 2.32 / 2.26 GiB |
| Whisper Large v3 MLX | 2.87 GiB | 15.85 s | 11.46 s | 4.44 / 4.19 GiB |

三套模型完整识别这段英文样本。中文样本中，Turbo 与 Large v3 都正确识别「推理额度」「实际用量」「专业术语」及三组数字，但都把「字幕」写成「字母」。Small 另有「带时间戳」与「专业术语」误识，并输出繁体中文。Turbo 在这台机器上提供了较好的速度、资源占用和短样本质量折中。模型来源见 [OpenAI Whisper](https://github.com/openai/whisper) 和 [MLX 社区权重](https://huggingface.co/collections/mlx-community/whisper)。

### 长静音回归

将上述中文样本重复六次，每段后加入 7 秒静音，组成 186.95 秒的 WAV。同一 Turbo 权重连续解码时，关闭前文条件只命中两处关键词，并出现无关句子和越界字幕。恢复前文条件后，未切段也命中六处。同样关闭前文条件时，完整 Large v3 命中五处，也出现了无关句子和越界字幕。当前 MLX worker 保留片段内部的前文条件，从长静音处切分，分别解码，按样本起点还原时间戳，并将每段字幕截在对应音频边界内。最终设置得到 28 条字幕，六处「推理额度」均可命中，时间戳都在音频范围内，重复导入命中缓存。启用切段、关闭前文条件的对照用时 25.44 秒。

## 端到端核对

使用项目 Python 3.12 运行了 81 项测试，全部通过。

| 入口 | 结果 |
|---|---|
| macOS CLI | 真实 MLX 推理、长静音回归、缓存复用 |
| macOS WorkBuddy MCP 配置 | 用已安装的实际配置和精简 PATH 启动，工具发现、中文 M4A 转写、SQLite 检索、SRT 导出、同一 stdio 进程内的总结桥接均通过。24 秒中文 M4A 的后台任务耗时 7.55 秒。桥接由测试客户端回填，桌面聊天模型验收待进行。 |
| faster-whisper CPU INT8 | 在 M4 以 faster-whisper 1.2.1 和 Small 权重实跑通过。Windows x64 真机与 NVIDIA 路径待验证。 |
| YouTube | 一条 19 秒公开短片解析成功，字幕缺失时走 yt-dlp 下载和本地 MLX 兜底，生成 4 条字幕。B站在线样本和带凭据的字幕路径待测。 |
| GitHub Actions | 已提供 macOS、Windows、Ubuntu 的核心测试与构建配置，等待在仓库远端运行。 |
