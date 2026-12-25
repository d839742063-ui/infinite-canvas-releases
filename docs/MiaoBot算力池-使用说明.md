# MiaoBot 算力池使用说明

图片和视频生成的 prompt 上限为 50000 个字符。调度端与算力提供端都需升级至 2.4.13 或以上，并重新连接 canvas-pool。实际可编码长度取决于模型。

## 同账号自动接单

1. 调度电脑安装新版画布并接入 MiaoBot 的 `canvas-pool` MCP。
2. 接单电脑启动本机 ComfyUI，准备对应模型和自定义节点。安装新版画布，在「共享设置 → 国内共享」登录同一账号并开启共享。
3. 画布默认启动接单服务，自动与同账号在线电脑配对。接单端无需安装 MiaoBot，也无需填写设备编号。
4. 若两台电脑此前已经登录且未配对，在两端在线时打开「MiaoBot 算力池 → 同步已登录的电脑」，验证一次当前账号密码。密码和临时登录会话不写入磁盘。
5. 在 MiaoBot 中调用 `list_devices` 查看空闲设备。确认后使用 `generate_image` 或 `generate_video`。用 `job_status` 查询，`get_result` 获取结果原件路径。

## 查询和调整工作流参数

两端均升级到 2.4.13 或以上，并在 MiaoBot 重新连接 canvas-pool。先用 `list_devices` 取得确切的设备别名，查看 workflows 和 device_defaults。旧版提供端不能执行新版文武双全。device_defaults 为 false 时暂时没有读取到桌面设置，请先在提供端打开画布。

向 `workflow_parameters` 传入 `{"device":"设备别名","model":"h3"}`。返回值包含参数名、当前值 current、默认值 default、数值范围或选项。clipName 的选项从该电脑的 ComfyUI 读取。按返回的参数名填写 params，例如下面的 generate_video 请求。

```json
{"device":"设备别名","model":"h3","prompt":"固定机位，镜头前的风铃轻轻摇动","params":{"duration":5,"transitionStep":4,"steps":8,"lowresScale":0.4,"combatSpeed":"on","speedValue":3}}
```

未填的参数继承执行电脑设置。本次覆盖不修改设备默认值。不要同时填写相同含义的顶层参数和 params 字段。具体工作流、参考素材和传输限制见 README。算力池不提供清理全局显存和额外的提示词重写开关。

## 控制使用

在「MiaoBot 算力池」调整本机支持的模型、每日限额和接单时段。关闭自动接单或国内共享会停止新的跨电脑派单。已提交给 ComfyUI 的任务可能继续执行。跨账号使用需在高级设置中手动授权。

生成提示词、任务参数和参考素材会通过国内中转发送到被选中的电脑。任务记录和生成文件可能保存在接单端 ComfyUI。仅绑定受信任的设备。

## MCP 配置

将下例中的安装目录替换为实际 Windows 安装目录。

```json
{
  "mcpServers": {
    "canvas-pool": {
      "command": "C:\\Path\\To\\InfiniteCanvas\\runtime\\python.exe",
      "args": ["-I", "-B", "C:\\Path\\To\\InfiniteCanvas\\mobile\\canvas_mcp.py"]
    }
  }
}
```

先让机器人调用 `list_devices`，确认设备与模型。每次生成指定唯一 `request_id`，重试沿用原编号，避免重复提交。等待中的任务可用 `cancel_job` 取消。
