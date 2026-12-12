# 无限画布 · 桌面版

一个纯本地的节点式创作画布：把文本、图片、视频、音频和本地 ComfyUI 工作流放进同一张画布，按项目独立保存，内容都留在自己的电脑上。

## 功能

- 节点画布：文字 / 图片 / 视频 / 音频 / 便签，可自由摆放、连线、分组
- 内置工作流：Qwen-Image 生图、局部重绘、元素移除、MOSS 文生图、SeedVR2 放大、MiniMax H3 视频，以及轻量 Tela H3 引擎（独立服务 + 可视化参数）
- 本地服务 `server.py`：静态托管 + ComfyUI / Tela 同源代理，避免跨域问题
- 移动端共享：通过 Tailscale 组网或公网 Funnel + 访问码，让手机 / iPad 打开同一张画布
- Windows 打包：NSIS 安装包 + WebView2 桌面壳 + 嵌入式 Python

## 目录结构

| 路径 | 说明 |
| --- | --- |
| `index.html` | 画布主程序（单文件前端） |
| `server.py` | 本地服务与同源 API 代理 |
| `mobile/` | 移动端页面、共享与账号模块 |
| `packaging/windows/` | Windows 打包脚本、NSIS 配置、桌面壳（C#） |
| `tela-bridge/` | Tela 引擎的 ComfyUI 自定义节点桥接（薄封装，仅源码） |
| `交接文档-给下一个Agent.md` | 项目技术交接文档 |
| `使用说明.txt` | 使用说明 |

## 运行（开发模式）

```bat
python server.py
```

浏览器打开 `http://127.0.0.1:8123/index.html`。生图/视频功能需要你本机另起 ComfyUI（默认 `127.0.0.1:8188`）。

> 注意：仓库中的 `packaging/windows/account-directory.json` 与 `central-account.json` 已做占位符脱敏，实际使用时请填入你自己的服务地址。

## 安全说明

- Tela H3 的 26GB 模型权重、VAE、自签证书私钥、历史安装包与备份均未包含在仓库中，请自行准备。
- 本仓库不含任何 token、密码或私钥。

版本：2.1.9
