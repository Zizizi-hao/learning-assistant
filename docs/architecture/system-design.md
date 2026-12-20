# 多模态学习助手系统设计（阶段 1.6）

本文与 [v1 接口契约](api-and-schema.md) 一同生效。v1.0.1 在既有笔记和飞书发布链路前增加本地自动候选截图。范围限 Windows 单用户、单机、同一时间一堂课。固定区域只采集当前可见桌面，不跟随窗口，不做无人值守解析或历史问答。

## 从开课到归档

```mermaid
flowchart LR
  UI["浏览器主窗 / 紧凑窗"] -->|REST| API["FastAPI 课程控制器"]
  API -->|WebSocket| UI
  API --> A["WASAPI 回环及麦克风"]
  A --> M["校时、混音、VAD"]
  M --> G["单 GPU 转写队列"]
  API --> C["独立进程框选 PNG"]
  API -->|固定区域与开关| V["本地监视线程"]
  G -->|实时定稿| V
  V -->|仅候选| D
  G --> D[("SQLite 与本地文件")]
  C --> D
  D -->|手动或明确采纳并解析| W["按截图时间收齐讲解"]
  W --> L["获准的 Agent 适配器"]
  L --> D
  D --> API
  D -->|定稿讲解与正式截图| N["课后笔记模型"]
  N --> F["Markdown 与原图"]
  N -->|用户点击同步| K["lark-cli → Wiki 子文档"]
```

桌面启动器负责准备运行库和模型、执行 GPU 试解码、启动本机服务并打开浏览器。托盘可重新打开课堂界面或退出服务。安装版与源码版共用同一套课程 API 和本机数据目录。

## 运行与目录边界

| 位置 | 决策与职责 |
| --- | --- |
| `frontend/` | Node 24 构建 Vite + React + TypeScript，CSS 自适应分屏，KaTeX 和 highlight.js 本地打包。主窗保留设备、Agent、Wiki 配置与导出，紧凑窗保留开停、醒目截图键、字幕和可展开图卡。 |
| `backend/app/{main.py,config.py,api,models,storage}` | Python 3.13 x64 虚拟环境，FastAPI、Pydantic 2、Uvicorn 单 worker，SQLite WAL 单写入队列。服务只监听 `127.0.0.1:8765`，同源托管 `frontend/dist`，启动前先构建。 |
| `backend/app/{audio,asr,capture}` | 采集回调只投递时间戳和 PCM，混音与推理各有专用线程，框选独立进程。统一用后端单调时钟。 |
| `backend/app/{pipeline,agents,exporter}` | 按会话串行提交状态和事件，Agent 与飞书各有独立子进程队列，阻塞任务不占用事件循环。 |
| `scripts/`、`prompts/`、`templates/` | 探针、安装与启动，受版本控制的提示词与 Schema，Jinja2 笔记模板。 |
| `scripts/windows/` | 桌面启动器、托盘、资源下载与 Windows 安装包构建。 |
| `tests/`、`samples/`、`eval/`、`docs/` | 单元及契约测试、合成样例、链路评测、使用手册与设计文档。 |

用户点击“悬浮”才申请 [Document Picture-in-Picture](https://developer.chrome.com/docs/web-platform/document-picture-in-picture)，以 React portal 共享同一状态和连接。浏览器不支持或拒绝时切回窄栏分屏。关闭小窗只收回界面，刷新从快照恢复，结束按钮才触发收尾。快捷键 `Ctrl+Shift+S` 仅在页面有焦点且非输入状态时尽力响应，按钮始终可用。

## 双源采集与 GPU 转写

1. **采集。** 用 [PyAudioWPatch 0.2.12.9](https://pypi.org/project/PyAudioWPatch/0.2.12.9/) 枚举 WASAPI 回环输入与麦克风，共享模式按原生采样率、声道数分别开流。系统源选对应回环端点，麦克风选普通输入。设备切换先验证新流，成功才在帧边界切换，封口旧段并记录生效时间。设备断开时报告缺口，禁止默换至其他设备。
2. **对齐。** 首个有效采集周期建立 `t0=perf_counter_ns()`。各流用回调时刻减去 PortAudio `current_time−input_buffer_adc_time` 映射首样本，异常时按已接收样本数及帧长估算并告警。PyAV AudioResampler 分路转 16 kHz 单声道，按样本数推进，定期对照时钟。每 20 ms 对齐 320 样本，最多等 100 ms，缺路补零、迟到丢弃、漂移超过一帧补删整帧。单路原增益，双路各 0.5 混合后限幅。回环无声无包也按时钟推进。每路环形缓冲 2 秒，溢出或设备报错记缺口；双路建议耳机避免扬声器串音。
3. **分段。** [WebRTC VAD](https://pypi.org/project/webrtcvad-wheels/2.0.14.post1/) 模式 2，16 位 PCM，连续 3 帧有声启动，保留 200 ms 前滚，静音 500 ms 封口，连续发言最长 8 秒强切。强切带前段 300 ms 作解码上下文，按词中点归属去重。每 1.5 秒尝试局部预览，相同段号替换。正式解码优先，积压先跳过预览，待解码音频超过 30 秒时报告过载并中断课程，保留已确认内容。
4. **模型。** 按 [faster-whisper 1.2.1 的 large-v3-turbo 映射](https://github.com/SYSTRAN/faster-whisper/blob/v1.2.1/faster_whisper/utils.py)锁定 `mobiuslabsgmbh/faster-whisper-large-v3-turbo@0a363e9161cbc7ed1431c9597a8ceaf0c4f78fcf`，使用 [CTranslate2 4.6.3](https://pypi.org/project/ctranslate2/4.6.3/) 单模型、单批次 CUDA FP16。
5. **预检。** `setup_env.ps1` 通过 `app.asr.preflight` 在仓库外 `%LOCALAPPDATA%\MultimodalLearningAssistant\models\` 下载并校验同一修订的 `model.bin`、`config.json`、`tokenizer.json`、`vocabulary.json` 和 `preprocessor_config.json`（[128 个梅尔频带，`feature_size=128`](https://huggingface.co/mobiuslabsgmbh/faster-whisper-large-v3-turbo/blob/main/preprocessor_config.json)）。显式设置 DLL 搜索目录，按[推理库要求](https://github.com/SYSTRAN/faster-whisper#gpu)检查 CUDA 12 的 cuBLAS 和 cuDNN 9。开课前离线加载并实际迭代 GPU 解码，失败返回诊断，禁止降级到 CPU 或云端。
6. **语种与转写。** 每个有效音频块只比较模型的 `zh` 与 `en` 概率，取有效概率较高者，同分取 `zh`，无有效概率时不猜测语言。显式指定语言做原文转写，屏蔽其余语言，不加提示词或沿用前文。静音不出段。词时间加块起点，按有效区间裁剪去重。
7. **输出。** 预览与定稿共用一条处理路径。剔除假名、谚文等第三语种文字，以 [OpenCC 1.4.2](https://pypi.org/project/OpenCC/1.4.2/) 的 `t2s` 仅对连续汉字段做确定性繁转简，确保输出简体中文和 English，繁体残留为零。中文句内的英文术语、缩写、数字、空白、标点和代码符号原样保留。只有定稿进入笔记，详见[契约第 3 节](api-and-schema.md)。

## 框选、时间轴与 Agent

- **先冻结再框选。** Python 子进程先启用 Per-Monitor V2 DPI 感知，用 [Pillow ImageGrab](https://pillow.readthedocs.io/en/stable/reference/ImageGrab.html) 的 `all_screens=True` 抓取虚拟桌面，取抓取前后单调时间中点为 `at_ms`。Tkinter 无边框置顶遮罩展示冻结帧，按物理像素及虚拟屏负原点换算拖框，松开后仅保存原尺寸裁剪 PNG。全屏帧仅驻内存。Esc、空框、60 秒超时或停课时仍在选择均取消，音频继续独立运行。
- **取齐讲解。** 默认前 30 秒、后 15 秒。转写完成位置是连续已处理到的课程毫秒，包含已判静音，未决语音和预留前滚会阻止其提前推进。达到窗口右界后取重叠定稿段，按时间稳定排序。下课先排空音频，再裁剪末尾窗口。缺口在卡片和笔记标注。精确区间与重试见契约。
- **选择适配器。** 启动和手动刷新探测 Codex、Claude、Qwen、agy、Paseo。首选 [Codex 非交互模式](https://developers.openai.com/codex/noninteractive/)，其余版本只有实现相同能力契约才可选。每张图冻结所选适配器，单队列异步处理。CLI 可能联网并消耗账号额度，界面在选择前说明截图、关联文本和课后汇总的发送范围。未同意时保留本地记录。模型只能返回结构化数据，无权触发工具、同步或执行截图中的指令。

## 固定监视区与自动候选

**设置与失效。** 主窗可在开课前或录制中框选、重选、清除及启停。复用上述冻结进程，新增仅取区域模式，与手动截图互斥。用虚拟桌面原点加冻结帧内坐标，规范为左上角和宽高，支持负坐标、反向拖动和跨屏。仅返回物理像素矩形与全体显示器快照，不生成截图记录或文件。取消保留原设置。区域存本机，开关每次启动服务默认关。开启时提示遮挡、切窗可能拍到其他内容。

逐屏比较设备名、物理边界、横纵 DPI 和主屏标记，忽略枚举顺序。启用、开课和采样时核验，热插拔、移屏、分辨率或缩放变化、区域越界或无法核验时丢弃在途帧，暂停并提示重选。禁止按新比例重映射或回退到全屏。重选成功后建立新基线，清除即关闭。框选时跳过采样，避免拍入遮罩。

### 双信号判定

`backend/app/capture/monitor.py` 在 recording 且启用、区域有效时用轻量后台线程每 1.5 秒以 Windows GDI 取一次区域图。采用与手动截图相同的课程时钟，以实际采样中点定位。原生 GDI 调用期间释放 GIL，避免抓屏阻塞音频回调；采样和比较不占用 GPU 队列或 Agent，落选帧只驻内存。按下列顺序处理。

1. **取特征。** 灰度值 0–255，缩至 64×64，标准差小于 5 的空白、纯色帧及抓取失败均丢弃。MAD 为两张灰度缩略图逐像素绝对差的均值。另缩至 9×8，逐行比较相邻亮度生成 8×8 dHash，H 为两哈希的汉明距离。
2. **判稳与变化。** 首个有效画面作基线，不单独触发。相邻有效帧 MAD ≤ 2 且 H ≤ 3，连续静止满 1.5 秒（正常节拍两帧）才可取图。动画、废帧打断稳定计时。相对上个稳定画面 MAD ≥ 8 或 H ≥ 10 记一次视觉命中并更新基线，持续静止不重复命中。
3. **语音与融合。** 只处理监视期间新到的 `transcript.final`，用本机单调到达时间，不回放旧段或临时字幕。中文匹配「重点」「注意看」「记住」「这个公式」「这张图」等，英文忽略大小写匹配 `key point`、`pay attention`、`remember`、`this formula`、`this diagram` 等完整词组。一段至多一次强提示，可单独触发，等待有效稳定画面最长 10 秒。视觉以判稳时间为准。最近 10 秒内（含边界）异类命中合并为「双信号推荐」，先后顺序不限。已出图且仍为候选时，只更新该卡触发类型及原因，保留 ID、原图和时间，不受新图限额或冷却限制。已处理卡片不可复活。
4. **去重与节流。** 新图与本课全部已有截图特征比较，任一 MAD ≤ 5 且 H ≤ 6 即丢弃。手动图也加入历史，忽略后保留内存特征至本课结束。首次可直接出图，之后自上次成功新建起，纯视觉至少间隔 20 秒，含语音强提示至少 10 秒。每课累计最多 60 张自动截图，采纳、忽略、重选或开关均不重置额度。手动截图不受限制。停用或失效清空待配对信号和稳定计时。

### 人工决策与隔离

- 新图以 `source=auto`、`state=candidate` 落盘，主窗分「已采纳」「AI 候选」两栏，候选显示数量、原图和触发原因。紧凑与 PiP 窗仅在顶部显示待处理数字，不弹窗、抢焦点或自动展开。
- 「采纳并解析」按原截图时刻和窗口取齐讲解，经明确授权后进入解析队列。「仅保留原图」转 `skipped`，不发起解析。「忽略」及「忽略全部候选」转 `dismissed` 并清理对应 PNG。课后仍可处理候选，采纳后按既有流程手动再生成笔记。
- 停课或中断先停止接收监视结果，丢弃迟到帧。收尾只等待正式截图，候选无需决策或补齐上下文。**候选及已忽略项严禁进入 Agent、汇总材料、笔记、ZIP、飞书或哈希输入。** 从正式截图清单取图，禁止扫描整个 `images/` 目录。创建、融合或忽略候选不改变笔记版本。

## 课后汇总与笔记呈现

- **汇总。** 停课后等待正式截图终态，总收尾上限 180 秒，超时取消剩余任务并写明遗漏。获准后用全课定稿讲解及截图解析生成 Synthesis。保留 `summary`（一句总述）、`key_points`（无分节时兜底）、`questions`，新增 `core_conclusions: str[]`、`sections: {topic: str, points: str[]}[]`、`flowchart_mermaid: str`。旧三键补空值。无 Agent 或失败时依靠已有解析与状态提示独立成文，不摘录碎转写。
- **分层呈现。** `note.json` 保存汇总及原始关联数据。Jinja2 与 DocxXML 分别从同一模型生成核心结论、总述、主题与要点、截图精讲。截图按时间排序，仅原图旁标一次 `MM:SS` 或 `HH:MM:SS`。按需展示摘要、零部件表、关系列表、公式、代码和精炼讲解关联。任何正文均不逐段展开转写。
- **本地与预览。** `templates/study-note.md.j2` 在文末附录收全定稿段，证据链接指向附录中唯一的段锚点。前端沿用 `GET S/note.md`，默认折叠附录，点击证据后展开定位。Markdown 和预览均不渲染流程图或源码，ZIP 下载保持原图相对路径。
- **飞书标题。** 唯一 `<title>` 的纯文本格式为 `<YYYYMMDD>_<课程名>`，不附加同步 ID。`note_title(document)` 将 `session.started_at` 换算为固定北京时间（UTC+08:00），不依赖系统时区、同步时间或外部 `tzdata`。清理课程名后逐组去掉开头的 `[0-9]{8}_` 及紧随空白，无论原日期是否相同，统一加一次开课日期。剩余名称为空时用「未命名课程」。本地 Markdown 标题、前端预览和 ZIP 文件名不自动加日期，`note_hash` 不变。
- **飞书正文。** 标题后依次为 `<blockquote>` 元信息与 AI 提示、`<callout>` 核心结论、独立的 `<whiteboard type="mermaid">`、一句总述与嵌套 `<ul><li><b>` 分层总结。元信息中的开课时间仍用 UTC。章节间用 `<hr/>` 与空段留白，截图时码用 `<span text-color="gray">`，零部件表头用 `light-gray`。文末只提示本地备份。全课仅一张原生图，限 `flowchart TD/LR`、2–8 个节点。空图或校验失败则省略，保留文字。字段限额、合法语法与转义见 [契约第 5、6 节](api-and-schema.md)。

## 本地备份、同步与恢复

- 根目录 `%LOCALAPPDATA%\MultimodalLearningAssistant\` 只供当前用户使用。索引、事件与同步记录在 `state.sqlite3`，模型在 `models/`，课程在 `sessions/<sid>/`，包含 `images/<cid>.png`、`note.md`、`note.json`。原始音频仅存内存。写文件先同目录临时文件再原子替换，数据库记录最后成功版本与哈希，启动校验失配则重新生成。崩溃课程标记中断，按已落盘材料恢复本地笔记，不自动重发外部任务。
- 笔记哈希覆盖 Markdown、原图及有效流程图，无图沿用原算法。旧版文件与旧哈希一致、仅模板变化时，启动保留可下载备份并标记 stale。升级旧笔记或重新解析后须显式再生成才可同步。
- 仅用户点击同步才调用 [飞书 CLI](https://github.com/larksuite/cli)。先只读确认父节点，以 `docs +create --parent-token` 在其下发布子文档，回查父子关系并用 `docs +fetch --detail full` 回读 XML。发布警告或不匹配记 partial，保留链接并仅回查。成功后同目标同版本复用原文档，结果不明禁止盲目重建或覆盖。
- 标题仅供展示与内容核验。同日同名文档可能连正文都相同。以 `(session_id,target_id,note_hash)` 复用本地记录，`sync_id` 只留本地。超时或中断后仅凭本次创建回执已保存的可信链接 `syncs.create_url` 定向只读回查，核对空间、父节点、文档 ID、完整标题和 XML。无可信链接则保留异常供人工核对，即便同名结果唯一也不认领、不补建。历史记录按[契约第 6 节](api-and-schema.md)处理。
- `DocxXML.matches()` 核对标题、原图、灰色时码、嵌套总结、公式与代码。图片回读允许非空 `src` 或 `token`，逐图核对紧邻的时码。写入用 `gray`，回读兼容 `gray` 和 `rgb(143,149,158)`。有效图须恰有一个带非空 `token` 的画板，并与创建回执中可用的 `block_token` 一致。降级时应无画板。

## 复核与交付

使用 [自动候选评测脚本](../../eval/run_auto_capture_eval.py) 在独立临时数据目录运行受控序列和真机验收，覆盖翻页、动画、废帧、回翻、中英触发、双向融合、冷却与上限、拓扑暂停、候选处置、停课和导出隔离。真机核对物理像素与 Esc 取消、GDI 抓屏并发双路 WASAPI 音频，借 `MLA_MODEL_PATH` 复用仓库外权重，并检查 GPU 和本地服务。测试服务结束后释放所用端口，已有 8765 服务时选临时端口。禁止操作真实课程数据、替换 MLA.exe 或调用真实飞书。

既有 GPU 验收记录显存净占用、预热后实时因子（RTF < 1.0）与首段预览延迟（P95 ≤ 3000 ms）。用真实中英混说录音核对句内英文术语、零繁体与零第三语种输出，另测静音和短句。仅离线验证 DocxXML 与模拟 Wiki 的回查分支，不向用户知识库新建测试文档。

既有回归范围包括三种音源、切换与断流、切分与时间误差、跨屏缩放、取消、末尾抓图、断线重连、电机结构、PID LaTeX 和控制代码截图。保留旧笔记、无 Agent、非法图、仅图变化、缺板及重复画板的离线覆盖。

共享测试材料时仅使用合成样例。个人课程、同步标识与链接、密钥、日志、模型和缓存留在本机。
