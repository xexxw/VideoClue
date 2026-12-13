# Changelog

## 0.1.5

- **分享文案解析与跨平台统一入库**：
  - 新增 `vs_core/adapters/share.py`，支持从手机分享文案提取单条链接、受控 3 跳短链展开、抖音/小红书/B站/YouTube 规范视频身份识别及敏感令牌（`xsec_token` / `SESSDATA` / 本地路径）脱敏；
  - `import_media` / `transcribe` / MCP `start_transcribe` 支持 `source_url`、`author`、`platform`、`ingest_method`、`expected_duration`、`clip_start`，分离原始来源链接与 `local_path`；通用网页按内容摘要区分同页多媒体，避免串用缓存。
- **Chrome / Edge 浏览器扩展（`extensions/videoclue-clipper/`）与本机配对上传**：
  - 零构建 MIT 扩展，基于 Manifest V3 `Service Worker + Offscreen Document` 支持「快速导入直链媒体」与「录制当前标签页音频（播完后转写，关闭弹窗不中断）」双模式，含智能视频候选排序与手动选择锁定；
  - 服务端新增显式 6 位配对码授权（`request → approve → claim → revoke`）、流式媒体上传（`POST /api/ingest/upload`）、容器魔数校验、30s 读取超时与并发限流；`serve` 模式新增 `stderr` 启动引导，Web UI 新增顶部配对审批栏与常驻撤销入口。
- **数据完整性保护、协作取消与性能优化**：
  - 统一全链路完整性判定（`suspected_partial` / `partial_recording` 不被误跳），建立质量优先级与有界容差（≤5% 且封顶 15s）的短媒体防覆盖保护；
  - 平台字幕与本地 ASR 后台任务全路径支持协作取消（`CANCELLED` 且不写库），修复任务完成瞬间的内存与 SQLite 状态竞态；
  - 合集增量同步改批量查库、延迟 `ffprobe` 探测、Web UI 轻量配对轮询（`?brief=1`），精简 `README.md` 与 `SKILL.md`（上下文缩减 35.6%），同步更新 DSH npm 壳包 `dsh-plugin-videoclue` 至 `0.1.5`。

## 0.1.4

- **零依赖 B站官方扫码登录 + 热加载生效**：
  - 新增纯标准库 `vs_core/bili_auth.py`（内置 ISO/IEC 18004 二维码编码、PNG 生成与终端半块字符渲染），对接 B站官方 `passport-login/web/qrcode/generate` + `poll`，扫码确认后自动以 `0600` 权限写入 `data/bili_cookies.txt` 并清理临时二维码图片，绝不输出凭证原文；
  - `Settings` 自动发现并热加载 `data/bili_cookies.txt`，扫码后立即生效，无需重启 WorkBuddy 或其他 MCP 连接器；
  - 新增 CLI `videoclue bili-login`（支持 `--generate-only` / `--poll <key>` 非阻塞模式）与 MCP 工具 `start_bili_login` / `poll_bili_login`（共 23 个工具），并在 `skills/videoclue/SKILL.md` 补充防 180 秒超时的立即展示引导。
- **修复 B站非 0 错误码构造 `SourceError` 撞参缺陷**：`VideoSeekError.__init__` 改为 positional-only `message`，`as_dict()` 防止 `context` 覆盖标准 `code`/`message`；`BilibiliAdapter` 改传 `upstream_code`/`upstream_message`，遇到 `-352` 风控时如实返回 `source_error` 与配置引导，不再抛出 `TypeError`。
- 同步更新 DSH npm 壳包 `dsh-plugin-videoclue` 至 `0.1.4`。

## 0.1.3

- **B站充电视频支持与防试看截断**：新增 `VS_BILI_COOKIES_FILE`（完整 Netscape Cookie 文件支持，传给 `yt-dlp` 时自动使用临时副本避免污染源文件）；`discover_videos` 透出 `is_charging` 标记；`BilibiliAdapter.fetch_audio` 增加试看音频时长截断拦截（`reason=preview_only`），精准按请求分 P 时长校验。
- **B站合集（UGC Season）精确选片与防误扩季**：`ParsedSource` 新增 `selected` 目标视频字段，全面覆盖 BV、`av`、`b23.tv` 短链与多 P（`?p=N`）链接；`batch-import`、`process --force` 与带 `?p=N` 的单链接不再误抓合集第 1 集或误重跑整季；越界分 P 直接报 `validation_error`；兼容历史非合集 `bilibili:av{aid}` 库键。
- **视频总时长保留**：`Store.save_transcript` 优先保留元数据总时长或库内已有时长，不再被片尾提前结束的末条字幕时间戳覆盖。
- **CrispASR CUDA 稳定性与国内镜像预下载**：
  - `CrispQwenASR.transcribe` 遇到 `--strict-pipeline` 单段强制对齐失败时自动宽松重试一次，遇到模型文件缺失则快速失败不空转；
  - ASR 临时音频目录迁至系统临时目录（`tempfile`），不再在 `data/` 下残留或触发批量删目录阈值；
  - `setup_asr.py windows-nvidia --mirror cn` 新增 3 个依赖模型（`qwen3-asr-1.7b-q8_0.gguf`、`qwen3-forced-aligner-0.6b-q8_0.gguf`、`ggml-silero-v6.2.0.bin`）的断点续传预下载，严格校验 `Content-Range`、`Content-Length`、精确文件字节数与魔数头，放开 Windows CUDA 档位的 Python 3.10+ 支持并放宽 `yt-dlp` 版本锁。
- **Windows SQLite WAL 并发修复**：`Store._connect()` 按库路径加进程内 `RLock` 串行化连接生命周期并仅初始化一次 WAL，彻底消除 Windows NTFS 下多线程轮询触发的 `attempt to write a readonly database`。
- 同步更新 DSH npm 壳包 `dsh-plugin-videoclue` 至 `0.1.3`。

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
