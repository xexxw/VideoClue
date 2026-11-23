# 参与开发

使用 Python 3.10 或更新版本运行核心测试。

```sh
python -m unittest discover -s tests -t . -v
python -m pip install build
python -m build
```

核心测试使用临时 SQLite 数据库、字幕夹具和模拟外部服务。修改 ASR 后端时，请在目标硬件上附上模型版本、音频时长、机器配置、转写用时和错误样例。修改 WorkBuddy 接入时，请复测工具发现、中文路径、长任务轮询和总结桥接。提交复现材料前移除凭据和私人媒体。

提交前运行 `ruff check .` 和 `node --check web/app.js`。覆盖率可用 `coverage run -m unittest discover -s tests -t .` 生成，运行 `coverage combine` 合并子进程的数据，再用 `coverage report -m` 查看。CI 保存 XML 报告。FFmpeg 可用时测试会覆盖实际音频归一化；完整 MLX／ONNX／CUDA 推理需要在对应硬件另测。

发布前从源码分发包或 ZIP 解压到含空格和中文的临时目录，按 README 导入并检索样例。用临时配置注册 MCP，从项目外启动并执行工具发现。确认发布包只含源码、文档、样例和安装入口，模型、虚拟环境、缓存、用户数据及凭据均排除。
