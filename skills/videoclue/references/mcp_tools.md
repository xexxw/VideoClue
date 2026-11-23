# MCP 工具

| 工具 | 常用参数 | 用途 |
|---|---|---|
| `get_asr_profiles` | 无 | 检测硬件并返回内置 ASR 配置和联网选型来源 |
| `get_status` | 无 | ASR、ffmpeg、yt-dlp、SQLite 能力与记录数量 |
| `import_local_file` | `path`、可选 `title` | 导入 SRT/VTT/字幕 JSON/TXT |
| `start_transcribe` | `path`、可选 `title`、`language`、`force` | 后台转写机器可访问的音视频文件 |
| `start_import_video` | `url`、可选 `force` | 后台导入 B站或 YouTube 视频、分 P 或合集 |
| `get_job` | `job_id` | 获取当前连接器的后台任务状态、结果或错误 |
| `search_subtitles` | `query`、可选 `key`、`limit` | 按字幕内容检索时间点 |
| `get_subtitles` | `key`、可选 `group_size`、`offset`、`limit` | 分页返回带时间戳的字幕 |
| `list_videos` / `list_collections` | 可选 `collection_id`（视频） | 查找已入库的视频和合集 |
| `start_analysis` | `kind`、`key` 或 `collection_id`、`question`、`level`、`force` | 后台总结、合集摘要或问答 |
| `llm_pending_requests` | 可选 `job_id`、`limit` | 获取待 WorkBuddy 回答的请求 |
| `llm_reply` | `id`、`content` 或 `error` | 回填确认过的请求 ID |

WorkBuddy 桥接顺序示例：

1. `start_analysis({"kind":"summary","key":"local:sample"})`。
2. `llm_pending_requests({"job_id":"第 1 步返回的值"})` 返回待答请求。用它的 `id` 提交 `llm_reply`。
3. `get_job` 使用第 1 步的 `job_id`。两个 ID 对应不同操作。仍在处理时，继续查看待答请求。
4. `READY` 的 `result` 包含最终总结。立即报告 `FAILED`，并在连接器重启后用影片键重新发起分析。

`import_video` 为原有同步入口。同步分析工具保留给 LLM 直连模式。
