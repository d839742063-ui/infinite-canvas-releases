# 无限画布 2.4.13

图片和视频生成的 prompt 上限为 50000 个字符。调度端与算力提供端都需升级至 2.4.13 或以上，并重新连接 canvas-pool。实际可编码长度取决于模型。

MiaoBot 算力池支持 8 套内置 ComfyUI 工作流。调度端和提供端均需更新，重新连接 MiaoBot 的画布 MCP 后调用 list_devices 查看设备版本及授权入口。清单不保证 ComfyUI 已安装所需模型。用 workflow_parameters 查询指定设备的参数名、当前值和选项，在生成请求中用 params 进行单次覆盖，见 [算力池说明](docs/MiaoBot算力池-使用说明.md)。文武双全从执行端画布读取模板及初始参数，明确指定的参数优先。保留算力池独立输出名，不保存元数据，不主动清理全局显存。

- generate_image 的 model 支持 qwen、moss、inpaint、remove、outpaint、seedvr2。编辑传 reference 文件名。局部重绘及移除需带遮罩的 PNG。扩图的 left、right、top、bottom 单位为像素。
- generate_video 支持 h3 和 relayvsr。h3 用 references 按顺序传入最多 9 图、3 视频、3 音频。视频超分用 reference 指定 MP4。文件放在 list_devices 返回的参考素材目录，合计最多 64 MB，输出限 256 MB。
- 同账号自动入池时 qwen 开放图片编辑和放大，h3 开放视频超分。跨账号授权及手动路由需列出具体模型。仅接收白名单参数，不接收任意 JSON 工作流。

### 后续工作流接入

Windows 打包时自动从 index.html 的内置 ComfyUI 预设生成算力池清单。开发时运行 `python packaging/windows/pool_presets.py` 同步源码清单。按现有格式声明独立 id、workflowJson、promptTargets 和带 node/input 的 params。标准单输出 SaveImage、SaveVideo 或 VHS_VideoCombine 可使用文本及一个 LoadImage 或 LoadVideo 输入。多素材、特殊开关、外部 API 和独立引擎需另行适配。更新两端后重新连接 MCP，手动授权列表需填入新模型 id。

## 2.4.11

共享网页及未安装 Harness 的电脑可以在「技能与记忆」启用提示词模式，发送时附带已选技能正文及启用的记忆。

移动端跟随所连电脑的初始参数。共享账号登录后可调用电脑上保存的 DeepSeek Key，调用费用计入该 Key，手机仅收到可用状态。手机已保存的 Key 优先。清空电脑上的 Key 可停止代用。

## 2.4.10

「AI 对话 → 技能与记忆」预置 ksrmj 和 seedance-clip-writer 两份提示词指令。新项目默认勾选，需手动开启 Harness。已有配置保留同名技能及原有选择，缺少的技能在有空位时补入，默认不勾选。可取消勾选或移除后保存。仅包含画布中已导入的正文，不包含独立 references 文件。

## 2.4.9

恢复「AI 对话 → 技能与记忆」。普通对话可直接使用 DeepSeek API。高级功能使用本机单独安装的 Node.js 和 DeepSeek Harness，安装包仅提供对接代码。未检测到组件时，可在「技能与记忆」中查看安装说明。勾选 DeepSeek Harness 并保存后，文字对话沿用画布的 API Key。

- 可以导入独立的 SKILL.md，勾选后由模型按需加载。只导入文本，依赖外部文件或工具的技能不能完整运行。
- 记忆可编辑，支持「记住：内容」。项目记忆只在本机同一项目跨对话使用。关闭记忆后停止附带，清空不会删除旧聊天里的原文。
- 开启后，历史消息、启用的记忆和技能内容可能发给 DeepSeek，按账号计费。含图对话走原有 Flash 接口并附带已选技能正文及记忆。共享网页不调用电脑上的 Harness。

Windows 更新时校验内置 Python 文件。文件一致时可在 MiaoBot 连接期间更新，若运行库需要替换，请先退出使用该运行库的程序。

## 2.4.7

视频粗剪新增缩略图时间轴。拖动片段左右两端裁剪，拖动中间排序，拖动刻度预览。放大时间轴可精调短片段。

节点式创作桌面应用，支持文本、图片、视频、音频素材和 ComfyUI 工作流。Windows 桌面版提供独立窗口、国内共享和 MiaoBot 算力池。

## 本版更新

桌面版选中一个或多个视频节点，右键「视频粗剪」。片段按画布从左至右排列，可拖动、分割、裁剪首尾、重复追加和静音。点击「合成到新节点」生成独立视频。按首段画幅等比适配，最高 1080p 级别，30 fps，优先 MP4，编码器不可用时尝试 WebM。关闭窗口会丢弃未合成的剪辑。长视频需要更多内存。

本地视频处理使用 Mediabunny 1.66.8，MPL 2.0，发行包原始模块与许可证位于 vendor 目录，源码见 https://github.com/Vanilagy/mediabunny/tree/v1.66.8 。

## 2.4.5

### 初始参数设置

在画布顶部点「初始参数设置」，左侧选择图片或视频模型，右侧调整参数。可分别点「设为图片默认」和「设为视频默认」。切换模型保留草稿，点「保存全部」生效。「恢复当前模型参数」只重置正在编辑的这一套，点「取消」即可放弃更改。

默认值保存在当前设备的画布本地存储中，跨项目使用。新建和连线拉出的节点各自获取一份参数。节点上单独修改、复制、导入或重新打开已保存的项目，均不会自动覆盖原有参数。H3 文本编码器选项来自当前连接的 ComfyUI。切换后端时，可重新打开设置检查可用的编码器。

## 2.4.2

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
