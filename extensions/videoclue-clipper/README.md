# VideoClue · 声迹 Browser Clipper (Chrome / Edge)

零构建、纯 JavaScript（Manifest V3）浏览器扩展，用于将当前浏览器标签页中你有权访问的视频/音频发送到本机 VideoClue 服务（默认 `http://127.0.0.1:8765`）进行本地转写与全文检索。

## 两种采集模式

1. **快速导入（直链媒体）**：当页面 `<video>` / `<audio>` 暴露可访问的 `http(s)` 媒体地址时，直接在当前已登录页面上下文拉取并上传至本机 VideoClue，无需等待完整播放。
2. **播放转写（标签页音频采集）**：当页面使用 `blob:` / MediaSource (MSE) 分片流或无法直链拉取时，经用户主动点击授权，通过 Chrome `tabCapture` API 采集当前标签页音频（纯音频 `audio/webm`，同时保持正常播放声音），停止后上传至本机转写。

> 注：受 DRM 保护的内容无法采集；本扩展仅处理用户有权访问的内容，且仅与本机 `127.0.0.1` 通信（首次自动配对 `X-VideoClue-Token`）。

## 安装方法（无需构建）

1. 先启动本机 VideoClue 服务：`python -m vs_core serve`（默认监听 `http://127.0.0.1:8765`）。
2. 打开 Chrome (`chrome://extensions`) 或 Edge (`edge://extensions`)，开启右上角 **开发者模式**。
3. 点击 **加载已解压的扩展程序**，选择本目录 `extensions/videoclue-clipper/`。
4. 打开任意视频页面，点击工具栏中的 **VideoClue · 声迹** 图标即可使用。
