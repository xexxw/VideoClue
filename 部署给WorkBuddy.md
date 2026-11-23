# 在 WorkBuddy 中部署声迹

先按 [README](README.md) 完成核心或转写运行时的安装。将源码目录放在长期可访问的位置。安装脚本会记录绝对 Python 和项目路径。

| 系统 | 安装命令 |
|---|---|
| macOS | `sh setup.sh` |
| Windows | 双击 `一键安装.bat`，或运行 `py -3 -X utf8 workbuddy_setup.py` |

脚本安装 `videoclue` Skill，并将同名 MCP 条目合并到 `~/.workbuddy/mcp.json`。遇到结构无效的 JSON 会退出。升级时运行 `python workbuddy_setup.py --update`，部署器会识别指向本项目的旧连接器并迁移为 `videoclue`，保留其他项目可能同名的连接器。更新会保留其他连接器及同名连接器的自定义环境变量，对现存配置创建备份。若旧条目设置了 `VS_ASR_ENGINE=off`，需要移除这项覆盖才能使用自动转写。

若当前 WorkBuddy 版本或企业策略采用自己的配置路径，运行 `python workbuddy_setup.py --print-config`，在 WorkBuddy 的「自定义连接器」编辑器中合并生成的 `videoclue` 对象。具体页面可参考 [腾讯设计的 WorkBuddy 接入说明](https://docs.ardot.tencent.com/ardot-mcp/ide-integration.html) 和 [WorkBuddy 连接器文档](https://open.workbuddy.cn/docs/connector)。

1. 在 WorkBuddy 连接器页打开「自定义连接器」，确认 `videoclue` 已启用并按界面提示信任。
2. 在聊天中请求「调用 videoclue 的 get_status」。应看到 `capabilities` 和 `stats`。
3. 给出 `data/sample.srt` 的绝对路径并请求导入，随后请它总结。正确流程是 `start_analysis`、`llm_pending_requests`、`llm_reply`、`get_job`。
4. 按 [本地模型配置](docs/asr-profiles.md) 配好对应 Qwen 后端后，提供本地音视频绝对路径，试一次 `start_transcribe` 和带时间戳检索。

迁移目录后重跑安装器并使用 `--update`。卸载时只移除 WorkBuddy 里的对应连接器和 `skills/videoclue`。项目的 SQLite 数据可另行保留。WorkBuddy 总结使用该客户端当前配置的模型，提交分析时字幕片段会进入该模型的上下文。

要求 WorkBuddy「联网按这台电脑挑最新的本地 ASR」时，Skill 会先调用 `get_asr_profiles`，再结合联网搜索核对公开权重、运行时和时间戳能力。

## 其他支持 stdio MCP 的 Agent

使用运行 VideoClue 的 Python 执行 `workbuddy_setup.py --print-config`。输出中的 `command` 和 `args` 使用绝对路径，可按客户端的 stdio 配置格式填入。若客户端使用不同的外层字段名，复制 `videoclue` 条目的值。客户端支持 Skills 时，可同时加载 `skills/videoclue/SKILL.md`；工具调用参数见 [MCP 工具参考](skills/videoclue/references/mcp_tools.md)。

示例任务可以从导入 `data/sample.srt` 的绝对路径开始，然后调用 `search_subtitles`。本地音频走 `start_transcribe` 和 `get_job`。兼容客户端若只需字幕工具，可从该条目的 `env` 移除 `VS_LLM_MODE=workbuddy`；需要总结时，可按桥接协议处理请求，或配置自己的 OpenAI 兼容 LLM。
