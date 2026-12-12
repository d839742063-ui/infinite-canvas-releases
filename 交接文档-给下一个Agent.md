# 画布工程项目交接文档

> 生成时间：2026-12-02 03:40，最后更新：2026-12-02 23:57（补入当晚 MOSS/SeedVR2 相关工作）
> 用途：换 agent 继续开发时，读这一份即可接上上下文。
> 配套原始日志：`.workbuddy/memory/2026-12-01.md`（逐条详细记录）、`.workbuddy/memory/MEMORY.md`（长期约定）。

---

## 一、项目概况

- **路径**：`E:/画布工程`（工作区），核心文件 `index.html`（约 5000 行，单文件应用）、`server.py`（199 行）、`start.bat`、`start.sh`、`使用说明.txt`。
- **产品**：本地无限画布，节点式编排 ComfyUI 工作流（图片/视频/音频/文本/便签节点），支持生图、局部重绘、元素移除、H3 视频生成。
- **运行**：双击 `start.bat` 启动 Canvas Server（`http://127.0.0.1:8123/index.html`），它同时做 `/comfy/*` 反向代理到 ComfyUI（`127.0.0.1:8188`）。ComfyUI 由用户自己启动（秋叶包，`D:\comfyui\感谢秋叶-ComfyUI-aki-v3.2\ComfyUI-aki-v3.2\python\python.exe`）。
- **最终目标**：打包成安装包交付。**打包动作等用户明确通知才执行，不要主动打包。**所有兼容逻辑（如跨域 WS 403 的同源代理）必须做进 `server.py` 随包分发，不要求用户改 ComfyUI 设置。

## 二、必须遵守的约定（用户明确要求）

1. **工作流互相隔离**：修改或新增某个工作流时，绝对不要改动已经做好的其他工作流。每个工作流（生图 / 元素移除 / 局部重绘 / 视频）独立维护；改 A 只动 A 的预设定义、`workflowJson`、桌面对应 JSON，不碰其他。
2. **操作前确认范围**：涉及桌面 `C:/Users/Administrator/Desktop/workflow/` 的文件时，只改目标文件并留 `.bak` 备份。
3. **有疑问直接问用户**：用户 2026-12-01 明确说过"以后有疑问直接问他"（针对外部拖入素材形态的澄清）。
4. **验证收尾不要停服务**：曾因验证后停掉 8123 服务导致用户页面报 "Failed to fetch"。验证完保持服务运行。
5. **注意后台服务会掉**：8123 的后台进程偶尔被系统清理（退出码 1073807364），用户问"任务中断了吗"或页面打不开时，先 `curl http://127.0.0.1:8123/index.html` 确认非空，必要时重启 `python server.py`。

## 三、六个内置工作流（技术速查）

预设都在 `index.html` 的 `IMAGE_PRESETS` / `VIDEO_PRESETS` 里（行号因改动会浮动，用 id 搜索更可靠）：
- `qwen-image-21` 生图
- `qwen-inpaint-21` 局部重绘
- `qwen-remove-21` 元素移除
- `moss-t2i` MOSS 文生图（当晚新增，见 3.5）
- `seedvr2-upscale` SeedVR2 高清放大（当晚新增，见 3.6）
- `minimax-h3-wenwu` 视频（当前为 bunny 释义版）

### 通用机制
- 预设结构：`{id, name, shortName, note, kind, workflowJson（单行 API JSON 字符串）, promptTargets:[{node,input}], maskImageNode?, defaultPrompt?, params:[...]}`。
- 参数注入：`runGeneration` 遍历 `params`，按 `p.node` / `p.input` 写入 `workflow`；`select` 型 `"true"/"false"` 转布尔；数值写入前按 ComfyUI 真实 min/max 钳制（`RANGES` 表）。
- 取预设统一用 `getPresetById(id)` / `getPresetForNode(node)`，**绝不能用 `getImagePreset`**（它只查 IMAGE_PRESETS，会静默回退到生图预设——曾导致视频参数改了被重置）。
- 遮罩类预设用 `maskImageNode` 字段 + `isMaskPreset()` / `isMaskNode()` 泛化。

### 1. 生图 qwen-image-21
- 来源：桌面 `Qwen-image21-生图-api.json`。提示词→500/488，预览 501，采样 490。
- 节点常驻面板 `.image-quick`（提示词上方）显示「画面比例 / 像素规模 MP」，仅此预设显示；`syncImageQuick()` 实现。

### 2. 局部重绘 qwen-inpaint-21
- 提示词→359.value + 386.text；涂抹图→**369** LoadImageGoohai（`maskImageNode:"369"`）；第二图→179.图像_02 + 255.image_02，靠新增 391 LoadImage(mode:4) 注入。
- 绿色遮罩：Goohai 格式 PNG（RGB=原图，alpha=255-遮罩，文件名 `__ghm-original-green-50-1-0-goohai.png`，带 `clipspace/... [input]`），直接传 `/upload/image`。
- 第二图按**连线顺序**自动识别（`linkedImageNodes` + `secondImageInfo`）：第一个连入图当主图，第二个当第二张，不需要点上传。
- 结果图预览上叠加绿色半透明遮罩（保留不清除，便于迭代）。

### 3. 元素移除 qwen-remove-21
- 来源：桌面 `Qwen2.1-turbo-9步-元素移除-API.json`（24 节点）。涂抹图→**193** LoadImageGoohai →201 裁剪→204 合成纯绿 →Remove LoRA 217→采样→输出 38。
- 提示词→118.prompt，默认 `"移除图像中的绿色区域"`（`defaultPrompt` 字段，生成时为空才回退）。
- 只有涂抹行，无第二图、无润色。

### 4. 视频 minimax-h3-wenwu（**当前为 bunny 释义版**）
- **2026-12-02 更新**：工作流换成桌面 `MiniMax_H3_终极篇-文武双全v2-H3跟词 bunny释义.json`（UI 格式 104 节点），转换成 API 格式 51 节点写进 `workflowJson`。
- 关键 ID（**改动时必须保持**）：263=Text 提示词、397=SelfLiftH3Sampler、261=BasicScheduler、252=ResolutionSelector、401=ChunkFeedForward、364=VHS_VideoCombine（输出）、329=ModelPreviewOverrideKJ（一采预览）、192=UNETLoader、38=CLIPLoader、19/23/25/26/27=素材加载、**999=LayerUtility: PurgeVRAM V2（释放缓存，末端）**。
- 新版新增：1000=BUNNY 语义桥配置、1001=应用语义桥、1002=StringConcatenate（给提示词自动加 `BUNNY,bunny_crisp_motion` 前缀）。链路：263→1002→265.prompt；265→1001→397.positive。
- 新模型：`minimax_h3_hybrid_fl2va_ref2va_b25-49-int8.safetensors`。
- 素材注入：`VIDEO_INPUT={images:[49,50,51,43,19,23,199,200,201],audios:[48,14,15],videos:[27,25,26]}` + `node.videoRefs`（图9/音3/视3）；删除未用占位节点时**必须清理 265 里对它们的引用**（否则 KeyError）。
- 一采预览：KJNodes WS 消息 `kj_preview_override`（base64 图）实时显示到节点 `.gen-preview-img`。
- **UI→API 转换经验（重要）**：该工作流含大量 SetNode/GetNode/Reroute 虚拟路由节点，直接按 object_info 顺序映射 widget 会错位（`selection.tau`、seed 后 `randomize` 控件、空值 `ref_image_size`）。正确做法是**以已验证的 API 版为模板**，按其 input keys 顺序映射新 UI 的 widgets_values，跳过 `randomize/fixed` 等 control_after_generate 值、空字符串沿用模板值，并展开 SetNode/GetNode/Reroute。转换后提交 `/prompt` 验证，只剩"素材 None"错误属预期（生成时注入）。

### 5. MOSS 文生图 moss-t2i（2026-12-02 晚新增）
- 来源：桌面 `workflow/YZ金鱼-MOSS-文生图.json`（UI 43节点/48连线）→ API 21节点。原 `index.html.bak-moss-20261202` 是加预设前备份。
- 关键 ID：88=提示词(PrimitiveStringMultiline)、8=分辨率(ResolutionSelector)、13=KSampler(seed/steps/cfg)、**12+95=SFT模型链 / 98+99=Base模型链**、19=SkipLayerGuidance(采样器 model 接 95 或 99)、51=QwenImagePromptOptimizer(润色/反推)、87=ComfySwitch(switch=true走润色)、97=LoadImage(反推图)、52=GoohaiDisplayAny(润色结果展示)、49=SaveImage、100=PurgeVRAM。
- **sft/base 切换**：提示词上方 `.moss-model-bar` 按钮，写 `modelSwitchValue` 伪参数(virtual)；生成时按 `modelSwitch` 配置删未选中链、改 19.model 接 95/99。
- **反推提示词**：`setNodeAsset` 里给 MOSS 节点上传图片→`runReversePrompt()` 提交精简子图(97/88/51/87/52)→取结果填 `node.text`（会覆盖，注意时序）。生成时反推图来源：`node.assetId` 或 `linkedImageNodes(node)[0].assetId`（连入图片）；无图则删 97+断 51.图像_01。有图无提示词时 `reverseAllowed` 放行。
- **重要认知**：MOSS 是**文生图**(EmptyFlux2LatentImage 空 latent)，图片只用于反推文字描述，不进 latent，生成图不会是原图重绘，只语义相关。
- 快捷参数 `.image-quick`：`aspectRatio`/`megapixels`（倍数取整已移回参数面板）；分辨率示例表 `resolutionTable` 仅 MOSS 显示。
- 润色结果提取依赖 `extractRewrittenPrompt` 识别 52 的孤海输出格式 `{"gh_display":[{text:...}]}`（见第六节踩坑）。

### 6. SeedVR2 高清放大 seedvr2-upscale（2026-12-02 晚新增）
- 13 节点；新增 200=LoadImage 作为放大输入，60=ResizeImageMaskNode、58=KSampler、64=UNETLoader(seedvr2_7b_nvfp4)、65=SaveImage、101=PurgeVRAM。
- **动态 combo 子参数键名（大坑）**：`ResizeImageMaskNode` 选 `"scale by multiplier"` 后，倍数参数在 API 里必须写成 **`"resize_type.multiplier":2`**（带父参数前缀），不是平铺 `"multiplier"`。写错会 HTTP400 `prompt_outputs_failed_validation`，画布显示"失败：[object Object]"。
- 快捷参数：`multiplier`(放大倍数, input=`resize_type.multiplier`) + `scaleMethod`(缩放方法)。只要上传/连入图片就能跑，不需要提示词（`upscaleAllowed` 放行）。
- 依赖模型：`seedvr2_7b_nvfp4.safetensors`、`seedvr2_ema_vae_fp16.safetensors`。

## 四、主要交互功能清单（已实现，勿重复造轮子）

- **节点拖动/选中**：单击标题栏拖动（`contenteditable=false`，`cursor:grab`）；双击标题进编辑（`endTitleEdit()` 显式复位，Esc/点外部退出）；媒体元素本身可拖动，只有 `.media-play/.media-actions/.caption-tools/.rb-resize/contenteditable` 拦截。
- **连线拾取**：`.edge-hit` 透明 14px 粗线绑事件，视觉 `.edge-path` `pointer-events:none`；双击/右键删连线。
- **多选拉线**：从选中节点之一拉线，把**全部选中节点**连到目标；拉到空白新建节点时同样全连（`pendingConnectSources` 数组）。
- **回车确认**：全局 keydown，INPUT/SELECT→dispatch change+blur；contenteditable→Enter 保存（Shift+Enter 换行）。
- **@ 素材引用**：提示词输入 `@` 弹 `#mentionPicker`，**只列前置连入的媒体节点**（`collectNodeAssets()` 只遍历 `incomingNodes`）；选中插入蓝色高亮 `<span class="mention">@素材名</span>`（纯文本进 node.text）。
- **素材标题**：上传/生成后标题 = 完整素材文件名（含扩展名），`friendlyMediaTitle()` + `loadState` 迁移旧数据。
- **润色框拖拽调高**：`.rb-resize` 手柄，高度存 `node.rbHeight`（72~1200px），按 zoom 换算。
- **导出画布**：按钮 `btnExportJson`（文字"导出画布"），`exportJson()` 打包节点/连线/参数+可选素材 dataUrl 成 `.json`。
- **进度系统**：同源 WS 代理（`/comfy/ws?clientId=..&__base=..`，server.py 的 `ws_proxy()` 去掉 Origin 解决 ComfyUI 403）；`startProgressWatch()` 监听 progress_state/progress/executing/execution_success；进度/一采预览**同时显示到源生成节点（靠 `node.showProgress` 标志，不改 generating）和结果节点**。
- **其他**：中键双击 fitView、右键下载/复制原图、剪贴板粘贴图片/视频、外部拖入素材变完整生成节点、连接横幅/看门狗、小地图、遮罩编辑器（油漆桶填充+自动填充勾选项）、局部重绘/生图常驻面板等。

**验证方式惯例**：用无头 Edge + CDP（`--remote-debugging-port`，`Runtime.evaluate`）测 DOM/交互；mock fetch + mock WebSocket 测生成链路；提交真 workflow 到 `/prompt` 看 `node_errors`。验证脚本用临时文件，**结束后删 hook（`window.__xxx=`）、删临时脚本、保持服务运行**。

## 五、完整改动时间线（摘要，详见日志）

| 阶段 | 主要工作 |
|---|---|
| 11-29~12-01 初 | 删除节点/中键适应/小地图；内置局部重绘预设+涂抹编辑器+第二图；节点选模型下拉；涂抹原图来源修复+连线双击删；释放缓存节点390+独立JSON；生成后继续画遮罩+红改绿；参考图合并+自动生成结果节点；隐藏提示浮层+状态栏常驻；"Failed to fetch"排查+代理预检；顶部连接横幅+右键下载；遮罩绿色预览；剪贴板粘贴+结果节点外观；第二图自动启用+粘贴视频分类；中键双击修复+右键复制原图；外部拖入=完整生成节点；第二图image-02节点修复 |
| 12-01 中 | ComfyUI llama_cpp 缺失修复（装 whl，需重启 ComfyUI）；局部重绘API JSON同步image-02+去勾选框；第二图按连线顺序识别；实时进度WS+局部重绘面板外移；预建结果节点显示进度+润色提示词；大进度条+润色开关；独立润色按钮→撤回改常驻勾选；进度"0跳下载"诊断（progress_state）；**跨域WS 403→同源代理（打包相关）**；生图润色也外置 |
| 12-01 后 | 遮罩填充漏洞多次迭代（凸包→连通域→**油漆桶+骨架层分层、墙半径0、默认自动填充**）；新增元素移除预设+泛化遮罩机制+默认提示词 |
| 12-01 深夜 | 部署视频预设（UI 104节点→API 47节点）+18参数+素材注入+停止按钮；调度器空白框修复；视频参数移到节点常驻+连线自动加载素材+一采预览；面板精简为10项横排；字体清晰度三轮（字号→字体渲染→**栅格化层根因：删 will-change/backdrop-filter**）；seed=-1/lowres越界修复；参数被重置/越界钳制 |
| 12-02 凌晨 | 拖动/连线拾取范围+视频预览进度同步+删导出JSON→恢复改名"导出画布"；生成时源节点参数被隐藏（showProgress）；视频加释放缓存999+标题栏单击拖动双击编辑；标题栏光标/退不出修复；所有输入框回车确认；润色框拖拽手柄；局部重绘遮罩/第二图状态修复；生图比例/MP外置；@素材引用；素材标题=文件名/@只连入/多选拉线；多选拉空白新建也全连；**H3 工作流换 bunny 释义版** |
| 12-02 晚 | **新增 MOSS 文生图 + SeedVR2 放大两个预设**（含 sft/base 切换、反推提示词、润色、快捷参数）；分辨率示例表折叠/样式/点击修复；润色框不显示(孤海gh_display格式)修复；qwen seed 超上限(2^50)修复；恢复 qwen2.1 比例/MP外置；有图无词放行；遮罩底图改回连入原图；SeedVR2 `resize_type.multiplier` 键名+错误显示 `[object Object]` 修复；画布灰网格加上又撤销回纯黑；文本节点加底色；提示词框方案3(紫色竖条+常驻标题) |

## 六、当前状态与已知事项

- `index.html` 387329 字节、`server.py` 7745 字节，均为最新；JS `node --check` 通过、无测试 hook 残留。
- 8123 服务在交接时确认 HTTP 200（后台任务可能被系统清理，见约定 5）；8188 ComfyUI 需用户自己开。
- 备份：`index.html.bak`（凌晨旧版）、`index.html.bak-moss-20261202`（加 MOSS/SeedVR2 前）；桌面 `workflow/` 下有 H3 相关 `.bak`。
- ComfyUI 已知无关告警：启动参数 `--use-sage-attention` 每步刷 utf-8 解码错误，已自动回退 pytorch attention，可去掉该参数止噪。
- 未做端到端完整视频/MOSS/SeedVR2 生成（耗时长），但提交的工作流已验证无结构/参数错误（SeedVR2 用真实图片 POST /prompt 返回 200）。
- 画布背景：纯黑 `#07070a`（灰网格曾加上又被用户要求撤销，别再加）。文本节点 `.node.text` 有深色底色 `#16161d`。

### 当晚踩坑速查（避免重复踩）

1. **ComfyUI 动态 combo 子参数**：API 格式里键名带父参数前缀（`resize_type.multiplier`），不是平铺。查 `object_info` 顶层 required 看不到子参数，别据此认为多余。校验失败看返回体 `node_errors[].errors[].details`，那才是真实原因。
2. **自定义节点输出格式不能猜**：孤海 `GoohaiDisplayAny` 实际返回 `{"ui":{"gh_display":[{text:...}]}}`，所以 history outputs 里是 `{gh_display:[{text}]}`。要读这类输出必须看插件源码 `return {"ui":...}` 段。`extractRewrittenPrompt` 的 textOf 键列表已含 `gh_display/display/Any/prompt/text/...`。
3. **多面板模板的 querySelector**：节点 HTML 同时含 `.video-quick` 和 `.image-quick`（hidden 控制显隐），节点内有 2 个 `.resolution-table`。找元素必须用 `btn.closest('.image-quick, .video-quick')` 限定容器，否则命中错误的那个。
4. **通用显示逻辑改动要回头补标记**：`syncImageQuick` 从"只认 qwen-image-21"改成"按 quick 标记"后，忘了给 qwen 的参数加 `quick:true`，导致它的比例/尺寸消失。改通用逻辑后检查所有原受益预设。
5. **改"样式"先确认是哪类节点**：用户说的"文本框"可能是 text 节点(`.node-body`)而非生成节点提示词框(`.caption-shell`)，两者模板不同。先看截图文字对应哪处默认文案。
6. **错误信息显示**：`comfyJson` 里 ComfyUI 的 `error` 常是对象，直接 `new Error(对象)` 会得到 `[object Object]`；已改 `errText()` + 拼 `node_errors.details`。
7. **随机 seed 上限**：用 `Math.random()*2^50`（1125899906842624），不能用 2^53——`Seed (rgthree)` 上限就是 2^50，超了报 `bigger than max`。
8. **反推图来源**：既有 `node.assetId`（节点上传）也有 `linkedImageNodes(node)[0].assetId`（连入图）。后者返回 `{node, assetId}` 对象，用 `.assetId`，不是 `.resultAssetId`。

## 七、给接手 Agent 的上手建议

1. 先读本文件 + `.workbuddy/memory/MEMORY.md`（约定）再动手。
2. 改任何工作流前，先明确"这是哪个预设"（现有 6 个），只改它的定义/JSON，别碰其他。
3. 改完必做：`node --check`（把 `<script>` 内容抽出来检查）、CDP 验证交互、提交 workflow 看 `node_errors`、清 hook/临时文件、**保持 8123 服务运行**。
4. 用户习惯发截图指出 UI 细节，回复要直接说改了什么、刷新即可、没打包。
5. 用户问"中断了吗/打包了吗"时如实回答；打包只在用户明确通知后做。
6. 遇到失败先判断是**用户输入错误还是代码 bug**：输入错误先说明原因并问用户要不要改，别自作主张兜底（见 MEMORY.md 约定）。
7. 本次对话中多次出现"我以为是 X 其实是 Y"的误判（润色框、文本框、按钮点不开、SeedVR2 报错）。排查时**优先查真实数据源**：ComfyUI `/history` 与插件源码，而不是靠推测改代码。
