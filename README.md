# 无限画布 2.4.2

节点式创作桌面应用，支持文本、图片、视频、音频素材和 ComfyUI 工作流。Windows 桌面版提供独立窗口、国内共享和 MiaoBot 算力池。

## 本版更新

- 修复部分平板浏览器缺少 AbortSignal 超时接口时共享项目无法启动的问题。
- 减少接收共享项目时的同步存储写入，清理失焦后残留的触摸状态。

- 登录国内共享账号后，桌面画布自动启动接单服务，并与同账号在线电脑配对。接单电脑无需安装 MiaoBot 或填写设备编号。
- MiaoBot 通过 `canvas-pool` MCP 查询设备并派发 Qwen、MOSS 图片和 H3 视频任务，结果原件回传调度电脑。
- 可在「共享设置 → MiaoBot 算力池」关闭自动接单、设置模型、每日限额和接单时段。跨账号授权保留在高级设置。
- 跨电脑连接统一经国内中转。项目和媒体保存在电脑上，中转在内存中转发媒体。

## 使用

从 [Releases](https://github.com/d839742063-ui/infinite-canvas-releases/releases) 下载 Windows x64 安装包。启动本机 ComfyUI，默认地址为 `http://127.0.0.1:8188`。

1. 在调度电脑配置 MiaoBot 的 `canvas-pool` MCP。其他电脑只需安装画布并启动对应的 ComfyUI 和模型。
2. 各电脑在「共享设置 → 国内共享」登录同一画布账号，保持共享开启。
3. 在 MiaoBot 中调用 `list_devices` 查看设备，再按需要调用 `generate_image` 或 `generate_video`。
4. 已登录旧版的电脑升级后，如未自动配对，在两端在线时到「MiaoBot 算力池 → 同步已登录的电脑」验证一次账号密码。临时会话和密码不写入磁盘。

两端均需运行画布，接单端须运行本机 ComfyUI。模型、插件、任务限额和时段影响接单。已提交到 ComfyUI 的任务可能继续执行。详细说明见 [MiaoBot 算力池](docs/MiaoBot算力池-使用说明.md)。

## 开发

- `index.html` 为画布界面，`server.py` 提供本地 API。
- `mobile/` 包含共享工作区、国内连接和 MCP 算力池。
- `packaging/windows/` 包含 Windows 桌面壳、NSIS 安装脚本和打包脚本。
- `relay_trial/` 包含中转服务源码和启动器。部署需自行配置服务器证书、路径和账号数据。
- `tests/` 包含本地和回环集成测试。部分 TLS 测试需要本地测试证书，详见 [开发说明](docs/开发说明.md)。

本地开发可运行 `python server.py`，打开 `http://127.0.0.1:8123/index.html`。桌面打包使用 `packaging/windows/build.ps1`，需要 NSIS、官方嵌入式 Python、WebView2 SDK 和 Microsoft WebView2 安装程序。

## 安全与范围

仅绑定受信任的电脑。使用自行部署的中转时须同步配置客户端证书信任、指纹与服务地址。仓库不包含账号数据库、私钥、模型权重、用户素材、安装包或运行缓存。公开的 `mobile/relay-ca.crt` 是客户端验证所需的 CA 公共证书。

许可证见 [LICENSE](LICENSE)。
