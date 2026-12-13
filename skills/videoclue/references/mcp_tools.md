# MCP 工具

| 工具 | 常用参数 | 用途 |
|---|---|---|
| `get_asr_profiles` | 无 | 检测硬件并返回内置 ASR 配置、基线新鲜度与联网选型来源 |
| `check_asr_updates` | 无 | 轻量联网检查上游 ASR 运行时与模型的最新 GitHub Release |
| `get_status` | 无 | ASR、ffmpeg、yt-dlp、SQLite 能力、记录数量与基线复核提醒 |
| `import_local_file` | `path`、可选 `title` | 导入 SRT/VTT/字幕 JSON/TXT |
| `start_transcribe` | `path`、可选 `title`、`language`、`source_url`、`author`、`platform`、`ingest_method`、`expected_duration`、`clip_start`、`force` | 本地音视频转写。预计原片时长和片段起点均为秒 |
| `start_bili_login` | 无 | 生成二维码，立即向用户展示 `qr_image` |
| `poll_bili_login` | `qrcode_key`、可选 `wait_seconds` | 轮询扫码结果，确认后检查登录态是否生效 |
| `start_import_video` | `url`、可选 `force` | 导入 B 站、YouTube、通用链接；抖音及小红书单视频为实验性支持 |
| `discover_videos` | `url`、可选 `limit`/`since`/`min_duration`/`max_duration` | 拉取 B站 UP主空间/YouTube 频道/合集候选元数据，供 Agent 非标筛选 |
| `start_batch_import` | `urls`、可选 `collection_title`/`subtitle_only`/`force`/`summarize` | 后台批量转写筛选后的视频子集并自动归入虚拟合集 |
| `get_job` | `job_id` | 获取后台任务进度、状态、结果或错误（支持重启后查持久化记录） |
| `cancel_job` | `job_id` | 申请取消导入或转写，继续查询终态；已完成的条目保留 |
| `search_subtitles` | `query`、可选 `key`、`limit` | 按字幕内容检索时间点，可选 mode(auto/exact/fuzzy)、context_seconds、compact |
| `get_subtitles` | `key`、可选 `group_size`、`offset`、`limit` | 分页返回带时间戳的字幕，可选 start_seconds、end_seconds、compact |
| `export_subtitles` | `key`、可选 `fmt`(`srt`/`txt`/`md`)、`out_path` | 多条用 collection_id、author 或 keys 代替 key（仅 md）。导出字幕文本或直接写入本地文件（MD 自动附可点击原片跳转时间戳） |
| `capture_frame` | `path_or_key`、`seconds`、可选 `out_path` | 用 FFmpeg 按时间戳截取本地视频单帧画面（适合 PPT/图表类视频） |
| `delete_video` | `key` | 删除已入库视频及其字幕、索引和摘要 |
| `list_videos` / `list_collections` | 可选 `collection_id`（视频） | 查找已入库的视频和合集 |
| `start_analysis` | `kind`、`key` 或 `collection_id`、`question`、`level`、`force` | 后台总结、合集摘要或问答 |
| `llm_pending_requests` | 可选 `job_id`、`limit` | 获取待 Agent 回答的桥接请求 |
| `llm_reply` | `id`、`content` 或 `error` | 回填确认过的请求 ID |

WorkBuddy 桥接顺序示例：

1. `start_analysis({"kind":"summary","key":"local:sample"})`。
2. `llm_pending_requests({"job_id":"第 1 步返回的值"})` 返回待答请求。用它的 `id` 提交 `llm_reply`。
3. `get_job` 使用第 1 步的 `job_id`。两个 ID 对应不同操作。仍在处理时，继续查看待答请求。
4. `READY` 的 `result` 包含最终总结。立即报告 `FAILED`，并在连接器重启后用影片键重新发起分析。

`import_video` 为原有同步入口。LLM 直连模式也可使用同步工具 `summarize_video`、`batch_summarize` 和 `ask_video`。
